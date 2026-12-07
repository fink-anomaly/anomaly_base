import json
import os
from datetime import timedelta
from pathlib import Path
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints


ZTFYear = Annotated[int, Field(strict=True, ge=2000, le=2099)]
DEFAULT_DISPLAY_DAYS = 10
DEFAULT_DISPLAY_COLUMNS = 2


class NotificationDisplaySettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    days: int = Field(strict=True, ge=1, le=timedelta.max.days)
    columns: int = Field(default=DEFAULT_DISPLAY_COLUMNS, strict=True, ge=1, le=3)


class NotificationFilter(BaseModel):
    model_config = ConfigDict(extra='forbid')

    ztf_years: list[ZTFYear] = Field(default_factory=list, max_length=100)
    min_abs_galactic_latitude: float | None = Field(default=None, strict=True, ge=0, le=90)


class SparkNotificationFilter(BaseModel):
    model_config = ConfigDict(extra='forbid')

    expression: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]


class FilterValidation(BaseModel):
    model_config = ConfigDict(extra='forbid')

    expression_hash: str = Field(pattern=r'^[0-9a-f]{64}$')
    result: Literal['valid', 'syntax', 'unsupported', 'analysis', 'execution']


class NotificationSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    notification_count: int | None = Field(default=None, strict=True, ge=0, le=500)
    filter: SparkNotificationFilter | NotificationFilter | None = None


# Records checked by a different policy or an older deployment must be re-saved.
SPARK_FILTER_POLICY = 'spark-3.5.8-row-filter-v1'
SPARK_FILTER_ERRORS = {
    'syntax': 'Spark could not parse this condition. Check its syntax.',
    'unsupported': 'Use a condition on one alert with supported Spark functions.',
    'analysis': 'Check the column names and types. The Spark condition must return a boolean.',
}
_validator = Lock()


class SparkValidationUnavailable(RuntimeError):
    pass


def check_spark_filter(expression: str, username: str) -> str:
    """Check one condition in a local Spark process without blocking other API routes."""
    if not _validator.acquire(blocking=False):
        raise SparkValidationUnavailable('Spark is checking another condition. Try again shortly.')
    try:
        with TemporaryDirectory(prefix='fink-spark-filter-') as directory:
            env = {
                'PATH': os.environ.get('PATH', os.defpath),
                'LANG': 'C.UTF-8',
                'SPARK_LOCAL_IP': '127.0.0.1',
                'PYSPARK_SUBMIT_ARGS': '--driver-memory 512m pyspark-shell',
                'TMPDIR': directory,
            }
            if java_home := os.environ.get('JAVA_HOME'):
                env['JAVA_HOME'] = java_home
            with subprocess.Popen(
                [sys.executable, '-I', str(Path(__file__).resolve())],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, cwd=directory, env=env, start_new_session=True,
            ) as worker:
                try:
                    stdout, _ = worker.communicate(json.dumps([expression, username]), timeout=25)
                except subprocess.TimeoutExpired as exc:
                    try:
                        os.killpg(worker.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    worker.communicate()
                    raise SparkValidationUnavailable('Spark validation took too long. Try again.') from exc
                result = stdout.strip()
                if worker.returncode or result not in ('valid', *SPARK_FILTER_ERRORS):
                    raise SparkValidationUnavailable('Spark validation is unavailable. Try again later.')
                return result
    except OSError as exc:
        raise SparkValidationUnavailable('Spark validation is unavailable. Try again later.') from exc
    finally:
        _validator.release()


# Accept row-local expressions, without subqueries, named parameters or user-defined functions.
FILTER_NODES = frozenset("""
    Literal UnresolvedAttribute UnresolvedFunction And Or Not EqualTo EqualNullSafe
    LessThan LessThanOrEqual GreaterThan GreaterThanOrEqual IsNull IsNotNull IsNaN
    IsTrue IsFalse IsNotTrue IsNotFalse In Like LikeAll LikeAny Between
    Add Subtract Multiply Divide IntegralDivide Remainder UnaryMinus UnaryPositive
    BitwiseAnd BitwiseOr BitwiseXor BitwiseNot Cast TryCast TryEval
    CaseWhen If Coalesce CurrentDate CurrentTimestamp
""".split())
FILTER_FUNCTIONS = frozenset("""
    abs acos asin atan atan2 ceil ceiling cos cosh exp floor ln log log10 log2
    pow power radians degrees round bround sign signum sin sinh sqrt tan tanh
    ascii contains endswith instr left length locate lower lcase
    ltrim right rtrim startswith substr substring translate
    trim upper ucase coalesce greatest least if ifnull nullif nvl nvl2 isnan
    nanvl pmod try_add try_subtract try_multiply try_divide try_mod
    current_date current_timestamp now year month day dayofmonth dayofweek
    dayofyear hour minute second date_add date_sub datediff date_trunc trunc
    to_date to_timestamp try_to_timestamp unix_date unix_timestamp
""".split())


def inspect_spark_filter(frame, expression):
    """Parse safely, then let Spark resolve the predicate against the alert schema."""
    from pyspark.sql.utils import AnalysisException, ParseException

    try:
        spark = frame.sparkSession
        parser = spark._jsparkSession.sessionState().sqlParser()
        pending = [(parser.parseExpression(expression), 0)]
        checked_functions = set()
        visited = 0
        while pending:
            node, depth = pending.pop()
            visited += 1
            kind = node.getClass().getSimpleName()
            if kind not in FILTER_NODES or depth > 40 or visited > 256:
                return "unsupported"
            if kind == "UnresolvedFunction":
                parts = node.nameParts()
                if parts.size() != 1:
                    return "unsupported"
                name = parts.apply(0).lower()
                if name not in FILTER_FUNCTIONS:
                    return "unsupported"
                if name not in checked_functions:
                    function = spark.catalog.getFunction(name)
                    if not (function.className or "").startswith(
                        "org.apache.spark.sql.catalyst.expressions."
                    ):
                        return "unsupported"
                    checked_functions.add(name)
            if kind == "UnresolvedAttribute" and node.nameParts().size() != 1:
                return "unsupported"
            children = node.children()
            pending.extend((children.apply(i), depth + 1) for i in range(children.size()))

        filtered = frame.filter(expression)
        # Force analysis without touching observations or sending anything.
        _ = filtered.schema
        return "valid"
    except ParseException:
        return "syntax"
    except AnalysisException:
        return "analysis"


def _worker():
    from pyspark.sql import SparkSession
    from pyspark.sql.types import DoubleType, FloatType, LongType, StringType, StructType, TimestampType

    expression, username = json.load(sys.stdin)
    # The same flattened columns selected by the ZTF archive_anomaly job.
    schema = (
        StructType().add('objectId', StringType()).add('candid', LongType())
        .add('ra', DoubleType()).add('dec', DoubleType()).add('rb', FloatType())
        .add(f'anomaly_score_{username}', DoubleType()).add('timestamp', TimestampType())
    )
    spark = (
        SparkSession.builder.master('local[1]').appName('Fink notification filter validation')
        .config('spark.ui.enabled', 'false')
        .config('spark.driver.host', '127.0.0.1')
        .config('spark.driver.bindAddress', '127.0.0.1')
        .config('spark.sql.session.timeZone', 'UTC')
        .getOrCreate()
    )
    try:
        result = inspect_spark_filter(spark.createDataFrame([], schema), expression)
    finally:
        spark.stop()
    print(result)


if __name__ == '__main__':
    _worker()

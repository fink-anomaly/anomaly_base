class AmbiguousReaction(Exception):
    """A historical label has more than one matching row."""

    def __init__(self):
        super().__init__("Multiple labels match this alert. Edit the intended row in the reaction history.")

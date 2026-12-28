"""Offline coordinator decisions for routine academic applications."""

_POLICY = ("free", "academic", "noncommercial", "service_allows", "scope_checked")
_BOOLEANS = _POLICY + ("minimum_fields_verified", "outage")
_ENUMS = {
    "procedure": ("registration", "data_request"),
    "receipt": ("not_submitted", "submitted", "unknown"),
    "human": (
        "none", "captcha", "mfa", "login", "email", "signature", "institution",
        "consent", "missing_info", "decision",
    ),
}
_FIELDS = frozenset(_BOOLEANS).union(_ENUMS)


def plan_application(facts: dict) -> dict:
    """Return a coordinator action without performing it.

    Require exactly the following facts. All flags are strict booleans.
    * procedure is 'registration' or 'data_request' for an ordinary procedure.
    * free, academic, noncommercial describe cost and intended use.
    * service_allows confirms the service permits this coordinator procedure.
    * scope_checked confirms the request was checked and is within approved scope.
    * minimum_fields_verified confirms independent verification of all and only
      the required fields. Never supply field values here.
    * receipt is 'not_submitted', 'submitted' or 'unknown'. Only the first
      permits a new application. Resolve any possible prior submission first.
    * human is 'none' only if no human step or further approval is needed.
      Otherwise use 'captcha', 'mfa', 'login', 'email', 'signature', 'institution',
      'consent', 'missing_info' or 'decision' for the pending step.
    * outage marks a technical failure.

    Invalid input raises ValueError without echoing the supplied data.
    """
    if (
        type(facts) is not dict
        or any(type(key) is not str for key in facts)
        or facts.keys() != _FIELDS
        or any(type(facts[key]) is not bool for key in _BOOLEANS)
        or any(
            type(facts[key]) is not str or facts[key] not in choices
            for key, choices in _ENUMS.items()
        )
    ):
        raise ValueError("Invalid application facts")

    # Even the receipt lookup itself may require an interactive check.
    if facts["human"] != "none":
        return {"action": "human_required", "kind": facts["human"]}
    if facts["receipt"] != "not_submitted":
        return {"action": "check_status"}
    if not all(facts[key] for key in _POLICY):
        return {"action": "human_required", "kind": "decision"}
    if not facts["minimum_fields_verified"]:
        return {"action": "human_required", "kind": "missing_info"}
    if facts["outage"]:
        return {"action": "retry_later"}
    return {"action": "submit_application"}

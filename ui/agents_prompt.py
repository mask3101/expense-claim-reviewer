"""Re-export the review prompt without importing the SDK at page load."""


def review_prompt(claim_id: str) -> str:
    from agents.reviewer_agent import review_prompt as _rp
    return _rp(claim_id)

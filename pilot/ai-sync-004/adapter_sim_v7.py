"""Simulation-only classification for GitHub adapter outcomes. No network."""
def classify(*, response, head_before, head_after, parent_of_after,
             manifest_matches, fingerprint_matches):
    if response == "success":
        if parent_of_after == head_before and manifest_matches and fingerprint_matches:
            return "committed"
        return "unknown"
    if response == "conflict_error":
        return "rejected_terminal" if head_after != head_before else "unknown"
    if response == "unknown":
        if head_after == head_before:
            return "not_committed"
        if parent_of_after == head_before and manifest_matches and fingerprint_matches:
            return "committed_reconciled"
        return "unknown_escalated"
    return "unknown"

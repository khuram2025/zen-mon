# Windows agent 1.19.3

The agent applies the IIS discovery setting even if the policy has no explicit folders. When IIS is absent the agent reports an empty folder list and the discovery status. Previous versions could quarantine this status or watch only the explicitly listed paths. Review files changed before the first successful baseline separately. Discovery cannot reconstruct earlier changes.

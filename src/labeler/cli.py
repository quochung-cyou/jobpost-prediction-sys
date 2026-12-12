from __future__ import annotations

import importlib
import sys

GROUPS = {
    "data": "labeler.data",
    "pricing": "labeler.pricing",
    "policy": "labeler.policy",
    "evaluate": "labeler.evaluate",
    "prefilter": "labeler.prefilter.cli",
    "llm": "labeler.llm.cli",
    "agent": "labeler.agent.cli",
    "redteam": "labeler.security.redteam",
    "analyze": "labeler.error_analysis",
    "costmodel": "labeler.costmodel",
    "external": "labeler.external",
    "app": "labeler.app.cli",
    "intake": "labeler.intake",
}


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in GROUPS:
        sys.exit("usage: labeler {" + ",".join(GROUPS) + "} ...")
    module = importlib.import_module(GROUPS[sys.argv[1]])
    module.main(sys.argv[2:])


if __name__ == "__main__":
    main()

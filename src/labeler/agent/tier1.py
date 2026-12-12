from __future__ import annotations

from labeler.agent import prompt
from labeler.agent.runtime import AgentBase, AgentRun, Clock
from labeler.policy import Policy
from labeler.prefilter.base import PrefilterOutput
from labeler.schemas import Posting
from labeler.security.injection import InjectionReport


class LabelingAgent(AgentBase):
    def run(
        self,
        posting: Posting,
        policy: Policy,
        clock: Clock,
        hints: PrefilterOutput | None = None,
        report: InjectionReport | None = None,
    ) -> AgentRun:
        run = AgentRun(role=self.cfg.role, model=self.cfg.model)
        body = {
            "max_tokens": self.cfg.max_tokens,
            "system": prompt.system_blocks(policy, method=self.method),
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": prompt.user_text(posting, hints, report)}],
                }
            ],
            "output_config": self._format(policy),
        }
        resp = self._call(run, body, clock, self.cfg.role)
        if resp is None:
            return run
        run = self._finish(run, policy, posting, body, resp, clock)
        if run.decision is not None and prompt.truncated_fields(posting):
            run.decision.reasons.append("truncated")
        return run

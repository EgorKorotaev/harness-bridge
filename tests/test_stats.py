from tests.test_store import Case
from harness_bridge.stats import summary
from harness_bridge.catalog import register, ROOT


class Stats(Case):
    def test_stats(self):
        register(self.s, ("a", "codex", str(ROOT), "gpt · low", "secret title", 1))
        for _ in range(2):
            self.s.event(
                "end",
                "a",
                key="test",
                usage=dict(last=dict(inputTokens=13, cachedInputTokens=8)),
                duration=7,
            )
        self.s.event("permission", "a")
        out = summary(self.s, "days=1 source=telegram h=codex model=gpt")
        for field in ("ответы 1", "cached 8", "input 13", "7.00 с", "permission 1", "output —"):
            self.assertIn(field, out)
        self.assertNotIn("secret", out)
        self.s.put("private:a", True)
        self.assertNotIn("input 13", summary(self.s))

// Test-only pi provider. FAKE_PLAN lists the outcome of each request in order:
// "blocked" (Codex's intermittent refusal), "other" (a non-retryable error) or "ok".
import { createAssistantMessageEventStream } from "@earendil-works/pi-ai/compat";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

const plan = (process.env.FAKE_PLAN ?? "ok").split(",");
let request = 0;

export default function (pi: ExtensionAPI) {
  pi.registerProvider("fake", {
    baseUrl: "http://127.0.0.1:9",
    apiKey: "unused",
    api: "fake-api",
    models: [{
      id: "fake", name: "fake", reasoning: false, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 8192, maxTokens: 1024,
    }],
    streamSimple(model) {
      const stream = createAssistantMessageEventStream();
      const outcome = plan[Math.min(request++, plan.length - 1)];
      const zero = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, total: 0 };
      const message: any = {
        role: "assistant", content: [], api: model.api, provider: model.provider, model: model.id,
        usage: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0, cost: zero },
        stopReason: "stop", timestamp: Date.now(),
      };
      queueMicrotask(() => {
        if (outcome === "ok") {
          message.content = [{ type: "text", text: "done" }];
          stream.push({ type: "start", partial: message });
          stream.push({ type: "done", reason: "stop", message });
        } else {
          message.stopReason = "error";
          message.errorMessage = outcome === "blocked" ? "Codex error: Request blocked." : "Codex error: something else.";
          stream.push({ type: "error", reason: "error", error: message });
        }
        stream.end();
      });
      return stream;
    },
  });
}

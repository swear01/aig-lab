import { execFile } from "node:child_process";
import { appendFileSync } from "node:fs";
import { join } from "node:path";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const RETRY_MARK = " [aig-lab: provider temporarily unavailable]";

function invoke(name: string, args: unknown, signal?: AbortSignal): Promise<string> {
  return new Promise((resolve, reject) => {
    const python = process.env.AIG_PYTHON;
    const bridge = process.env.AIG_BRIDGE;
    if (!python || !bridge) return reject();
    const child = execFile(python, [bridge], { signal, maxBuffer: 1024 * 1024 }, (error, text) => {
      if (error) reject();
      else resolve(text);
    });
    child.stdin!.on("error", () => reject());
    child.stdin!.end(JSON.stringify({ name, arguments: args }));
  });
}

export default function (pi: ExtensionAPI) {
  const names: string[] = [];
  const fields: string[] = JSON.parse(process.env.AIG_FIELDS!);
  const tasks = Object.fromEntries(fields.map((field, index) =>
    [field, index === 0 ? Type.String() : Type.Optional(Type.String())]));
  function add(name: string, description: string, field: "code" | "task") {
    names.push(name);
    pi.registerTool({
      name, label: name, description,
      parameters: Type.Object(
        field === "task" ? tasks : {code: Type.String()},
        {additionalProperties: false}
      ),
      executionMode: "sequential",
      async execute(_id, args, signal) {
        try {
          const text = await invoke(name, args, signal);
          return { content: [{ type: "text", text }], details: {} };
        } catch {
          if (!signal?.aborted) appendFileSync(join(process.env.AIG_OUT!, "infra_error"), "Pi bridge failed\n");
          throw new Error(signal?.aborted ? "Cancelled" : "Tool bridge failed");
        }
      }
    });
  }
  add("run_python", "Execute Python in this task's offline /work directory. Files persist. Returns stdout and stderr.", "code");
  add("submit", "Run Python that prints a single AAG to stdout. Get the host verdict, AND count, depth or counterexample.", "code");
  if (process.env.AIG_CHILD === "0" && fields.length) {
    add("delegate", process.env.AIG_DELEGATE!, "task");
  }
  // pi does not retry Codex's "Request blocked.", an intermittent provider refusal. Mark exactly
  // that error retryable; the harness strips the mark again. Every other error is left alone.
  pi.on("message_end", (event) => {
    const message = event.message;
    if (message.role === "assistant" && message.stopReason === "error"
        && message.errorMessage === "Codex error: Request blocked.") {
      return { message: { ...message, errorMessage: message.errorMessage + RETRY_MARK } };
    }
  });
  pi.on("session_start", () => {
    pi.setActiveTools(names);
    process.stderr.write("AIG_TOOLS=" + JSON.stringify(pi.getActiveTools()) + "\n");
  });
}

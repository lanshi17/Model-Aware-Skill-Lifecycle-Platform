// skill-lifecycle: append one line per skill read to a local JSONL ledger.
// Installed at ~/.omp/agent/hooks/post/skill-lifecycle.js.
// Records only local reads of skill://<name>; never blocks a tool call.
import { appendFileSync, mkdirSync } from "node:fs";
import { homedir, hostname } from "node:os";
import { dirname, join } from "node:path";

function ledgerPath() {
	if (process.env.SKILL_LIFECYCLE_EVENTS) return process.env.SKILL_LIFECYCLE_EVENTS;
	return join(homedir(), ".agents", "skills", ".skill-lifecycle.jsonl");
}

function deviceId() {
	const raw = process.env.SKILL_LIFECYCLE_DEVICE || hostname() || "unknown";
	return raw.replace(/[^A-Za-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 48) || "unknown";
}

function record(skill, detail) {
	const line = JSON.stringify({
		ts: new Date().toISOString(),
		event: "skill.read",
		skill,
		source: "hook",
		device: deviceId(),
		cwd: process.cwd(),
		detail,
		data: {},
	});
	const file = ledgerPath();
	mkdirSync(dirname(file), { recursive: true });
	appendFileSync(file, line + "\n");
}

export default function hook(pi) {
	pi.on("tool_result", (event) => {
		try {
			if (event?.isError || event?.toolName !== "read") return;
			const p = String(event?.input?.path ?? "");
			const m = /^skill:\/\/([^/?#]+)/.exec(p);
			if (!m) return;
			record(m[1], p);
		} catch {
			// telemetry must never break a tool call
		}
	});
}

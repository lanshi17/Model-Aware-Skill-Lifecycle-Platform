// skill-lifecycle: append one line per skill read to local and shared ledgers.
// Installed at ~/.omp/agent/hooks/post/skill-lifecycle.js.
// Records only local reads of skill://<name>; never blocks a tool call.
import { appendFileSync, existsSync, mkdirSync } from "node:fs";
import { homedir, hostname } from "node:os";
import { dirname, join } from "node:path";

const OFF_VALUES = new Set(["0", "off", "false", "none"]);

function isOff(value) {
	return OFF_VALUES.has(String(value).trim().toLowerCase());
}

function skillsRoot() {
	return process.env.SKILL_LIFECYCLE_SKILLS_ROOT || join(homedir(), ".agents", "skills");
}

function sharedLedgerDir() {
	const shared = process.env.SKILL_LIFECYCLE_SHARED_LEDGER;
	if (shared !== undefined && shared !== "") {
		return isOff(shared) ? null : shared;
	}
	const candidate = join(skillsRoot(), ".skill-lifecycle-shared");
	return existsSync(candidate) ? candidate : null;
}

function ledgerPaths() {
	const paths = [];
	const override = process.env.SKILL_LIFECYCLE_EVENTS;
	if (override) {
		if (!isOff(override)) paths.push(override);
	} else {
		paths.push(join(homedir(), ".agents", "skills", ".skill-lifecycle.jsonl"));
	}
	const shared = sharedLedgerDir();
	if (shared) {
		paths.push(join(shared, `${deviceId()}.jsonl`));
	}
	return [...new Set(paths)];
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
	for (const file of ledgerPaths()) {
		try {
			mkdirSync(dirname(file), { recursive: true });
			appendFileSync(file, line + "\n");
		} catch {
			// telemetry must never break a tool call
		}
	}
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

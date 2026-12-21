# Termux + ADB Bridge — Agent Framework

This framework describes how to integrate the `termux-adb-agent-bridge` skill into an n8n Agent, including how to attach the skill, define custom tools that wrap the bridge API, and set up tasks the agent can perform.

## 1. Attach the skill to an agent

In the n8n Agent builder, attach the `termux-adb-agent-bridge` skill (skill ID `skill_1dffVJDuxJEHiG92` in your project) to the agent. The skill tells the agent when it should apply the Termux + ADB bridge operating procedure.

## 2. Define custom tools for bridge endpoints

Create custom tools on the agent that map to each bridge endpoint. Example tool shapes:

### termux_health
- Description: Check bridge health and list authorized ADB devices.
- Operation: GET /health
- No parameters required.

### termux_run
- Description: Run a shell command in Termux.
- Operation: POST /termux/run
- Parameters: `command` (string), `cwd` (optional string)

### termux_start
- Description: Start a long-running Termux command and return a job ID.
- Operation: POST /termux/start
- Parameters: `command` (string), `cwd` (optional string)

### termux_job
- Description: Poll the status and output of a started job.
- Operation: GET /termux/job/{job_id}
- Parameters: `job_id` (string)

### adb_run
- Description: Execute an ADB command against the connected device.
- Operation: POST /adb/run
- Parameters: `args` (array of strings), `serial` (optional string)

### adb_screenshot
- Description: Capture a screenshot of the device display.
- Operation: GET /screenshot
- No parameters required.

## 3. Define agent tasks

Set up tasks the agent can execute using these tools:

- **Diagnose bridge**: Call `termux_health`, verify exactly one authorized device, report device model and Android version.
- **Run Termux command**: Accept a command from the user, call `termux_run`, return output.
- **Start long build**: Call `termux_start`, poll `termux_job` until complete, return final output.
- **ADB shell operation**: Accept ADB args from the user, call `adb_run` with optional serial selection.
- **Capture screenshot**: Call `adb_screenshot` only when needed to verify a UI action.

## 4. Pairing and authorization flow

Before the agent can use any bridge tool:

1. Confirm the user has started the bridge on their Termux device and the HTTPS tunnel is live.
2. The agent initiates pairing via the bridge client; the user reviews and approves locally with `bridge_pair.py`.
3. The agent signs every request with the ephemeral HMAC session key.
4. Sessions expire after four hours or when the bridge stops.

## 5. Security rules the agent must follow

- Never print or persist the session key, admin key, tunnel URL, device serial, or local IP.
- Never expose ADB ports 5037 or 5555 to the internet.
- Before destructive actions (delete, uninstall, reset, publish, send), explain the exact action and get user confirmation.
- Do not inspect unrelated notifications, galleries, files, or apps via screenshot.
- Use a dedicated test device, not a personal daily-driver phone.

## 6. Discovery

n8n skill discovery scans for a file named exactly `SKILL.md` (uppercase) at the repository root. This file provides that entry point. The lowercase `skill.md` in the original branch is kept for compatibility but is not picked up by discovery.

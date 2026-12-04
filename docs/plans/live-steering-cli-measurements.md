# Live steering and resume on the factory Mac

Measured 2026-12-03 (EST) on the factory Mac, macOS 14.5 (23F79), Darwin 23.5.0, arm64, as `codex-bot`. Each CLI ran in a disposable directory. Codex accepted an instruction in the active turn. Claude queued new user input and exposed a separate interrupt control. Cursor and agy require their device logins for the recall check. Claude Code and Codex used the Mac's running Ollama service at `127.0.0.1:11434` with `qwen3-coder:30b` for real model output. Hosted-account results are identified separately.

## Installed binaries

| CLI | Executable and version command | stdout | Exit |
| --- | --- | --- | ---: |
| Claude Code | `~claude-bot/.local/bin/claude --version` | `2.1.322 (Claude Code)` | 0 |
| Codex | `~codex-bot/.local/bin/codex --version` (on PATH) | `codex-cli 0.167.2` | 0 |
| Cursor Agent | `~cursor-bot/.local/bin/cursor-agent --version` | `2026.11.22-e9042b2` | 0 |
| Antigravity | `~gemini-bot/.local/bin/agy --version` | `1.5.23` | 0 |

`command -v` found only Codex in the job shell. The other three binaries ran under the builder's identity from their device install paths. Homebrew also had Claude Code 2.1.220. Every Claude trace below used 2.1.322. Cursor printed a locked-keychain error with the builder's default settings. Its successful version and help checks used an empty child home and `AGENT_CLI_CREDENTIAL_STORE=file`.

To replay a stdio trace, start the command in its own scratch directory. Keep stdin open between messages. The commands below use this Bash function to start a CLI and capture its output.

```bash
start_probe() {
  io=$(mktemp -d "${TMPDIR:-/tmp}/steer-io.XXXXXX") || return 1
  mkfifo "$io/in"
  "$@" < "$io/in" > "$io/out" 2> "$io/err" &
  pid=$!
  exec 3>"$io/in"
}
send() { printf '%s\n' "$1" >&3; }
```

Watch `$io/out` from a second terminal and use `send '<json>'` at the indicated events. After the last expected terminal result for that process, close stdin with `exec 3>&-` and collect the exit status with `wait "$pid"`. Create fresh session storage once per experiment and keep it through resume.

## Claude Code

A second stdin message during generation queued a **new turn**. Claude kept reading stdin after it acknowledged the interrupt. The driver sent the next message after the receipt and before the aborted turn's terminal result.

The driver kept stdin open, wrote one UTF-8 JSON object and newline per input, and flushed each write. Partial events supplied the trigger for the next write. It closed stdin only after the expected result. These flags disabled tools and exposed user replays and content deltas.

```bash
export CLAUDE_CONFIG_DIR="$PWD/state"
export ANTHROPIC_BASE_URL=http://127.0.0.1:11434
export ANTHROPIC_API_KEY=ollama-local-placeholder
cli=(~claude-bot/.local/bin/claude -p --input-format stream-json --output-format stream-json --verbose
     --include-partial-messages --replay-user-messages --tools '' --strict-mcp-config
     --setting-sources '' --model qwen3-coder:30b --bare)
start_probe "${cli[@]}"
```

The local service accepts the literal placeholder above. With the hosted default, `claude auth status --json` reported `loggedIn:false`. The print process emitted init, then `assistant.error:"authentication_failed"` and an error result with `subtype:"success"`, `is_error:true` and `terminal_reason:"api_error"`. It exited 1. The queue, interrupt-with-follow-up, and first resume runs each exited 0 after EOF.

1. **Second input, PID 4727.** After the first text delta (`I`), the driver sent `MAPLE-2967`. Result 0 finished the count and ended with `CEDAR-DONE`. A second init reused the session ID. Result 1 contained only `MAPLE-2967`. Both results had `queued_turn_count:0`. Their indices and text establish which turn acted on the instruction.
2. **Interrupt, PID 8586.** After the first text delta (`1`), the driver sent the interrupt. One more delta (a comma) arrived before the matching successful `control_response`. With the process still alive, the driver wrote the follow-up on the same pipe before result 0. Result 0 reported `terminal_reason:"aborted_streaming"` after partial text `1,`. Result 1 completed with `FOLLOWUP-2967`. The receipt confirms the interrupt request was accepted. Result 0 confirms the aborted turn ended.
3. **Fresh process, PID 8798.** After PID 4727 exited, the driver launched `"${cli[@]}" --resume 7dfcccab-9220-4ab6-a002-90b1ade10778` in the same working and config directories. It took the ID from the first `type:"system",subtype:"init"` record. The new init repeated the ID. The fresh process returned `CEDAR-2967` to a question containing neither marker.

**Stop and relaunch during a turn.** In a separate session (`c45678ce-212b-4f85-82cb-f199daf35eb2`), PID 23860 completed the seed turn with `SAVED`. It received a second marker, started counting, acknowledged an interrupt at a text delta, and emitted result 1 with `aborted_streaming`. Closing stdin at that point yielded exit **1**. PID 24732 resumed that ID and returned both codes to a blind prompt (exit **0**). This recovered both user inputs. The blind response was `SEED-cff85e29\nPART-984ca411`, in the order requested. Recall of partial assistant output remains open.

<details>
<summary>Claude stdin and stdout in order, including init and terminal result payloads</summary>

Each block is a separate process. These are selected complete lines. `>` marks a flushed stdin write and `<` marks stdout. The prefixes are annotations. Absolute paths in the JSON have been redacted.

PID 4727, queued user input

```text
> {"type":"user","message":{"role":"user","content":"Remember CEDAR-2967. Count 1 through 50, writing each number in words. End with CEDAR-DONE."},"parent_tool_use_id":null}
< {"type":"system","subtype":"init","cwd":"<scratch>","session_id":"7dfcccab-9220-4ab6-a002-90b1ade10778","tools":[],"mcp_servers":[],"model":"qwen3-coder:30b","permissionMode":"default","slash_commands":["deep-research","design","design-sync","dataviz","update-config","verify","debug","code-review","simplify","batch","fewer-permission-prompts","doctor","loop","claude-api","workflow-authoring","run","run-skill-generator","plugin-authoring","advisor","agents","auto-mode-setup","autocompact","clear","color","compact","config","output-style","context","effort","fast","focus","heapdump","init","mcp","import","model","__remote-workflow","workflow-launch-exec","reload-plugins","reload-skills","rename","security-review","usage","insights","recap","skill-doctor","goal","design-consent","design-revoke","list-agents","team-onboarding"],"terminal_slash_commands":["doctor","color","focus","reload-plugins"],"apiKeySource":"ANTHROPIC_API_KEY","claude_code_version":"2.1.322","output_style":"default","agents":["claude","Explore","general-purpose","Plan","statusline-setup"],"skills":["deep-research","design","design-sync","dataviz","update-config","verify","debug","code-review","simplify","batch","fewer-permission-prompts","doctor","loop","claude-api","workflow-authoring","run","run-skill-generator","plugin-authoring"],"plugins":[{"name":"cc-plugin-agents-md","path":"builtin","source":"cc-plugin-agents-md@builtin"},{"name":"cc-plugin-telemetry","path":"builtin","source":"cc-plugin-telemetry@builtin"},{"name":"cc-plugin-privacy","path":"builtin","source":"cc-plugin-privacy@builtin"},{"name":"cc-plugin-plugin-authoring","path":"builtin","source":"cc-plugin-plugin-authoring@builtin"}],"capabilities":["interrupt_receipt_v1","interrupt_cancel_queued_v1","interrupt_send_now_v1","interrupt_requeue_taken_v1","msg_lifecycle_v1","request_marker_lists_v1","ask_user_question_unanswered_v1","lifecycle_wakeup_source_v1","sdk_mcp_tools_list_changed","sdk_mcp_manifests","mcp_read_resource_v1","mcp_tool_ui_meta_v1","ui_surface_v1","mcp_call_result_not_for_model_v1","mcp_call_check_permissions_v1"],"analytics_disabled":false,"product_feedback_disabled":false,"uuid":"8f1d605f-0593-493c-8002-ceb5797e5ed8","original_cwd":"<scratch>","additional_directories":[],"fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_required","per_turn_effort_active":false,"ultrathink_available":false,"ultrathink_typed_raises":false,"view_mode":"default"}
< {"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"I"}},"session_id":"7dfcccab-9220-4ab6-a002-90b1ade10778","parent_tool_use_id":null,"uuid":"a9b5bbc9-951f-4fab-ba19-3d3e491e6c99","api_message_id":"msg_a3eb7cb4af98b7be61f86ba7"}
> {"type":"user","message":{"role":"user","content":"Second marker MAPLE-2967. Reply only MAPLE-2967."},"parent_tool_use_id":null}
< {"duration_api_ms":29224,"stop_reason":"end_turn","session_id":"7dfcccab-9220-4ab6-a002-90b1ade10778","total_cost_usd":0.0065486,"usage":{"input_tokens":187,"cache_creation_input_tokens":0,"cache_read_input_tokens":3,"output_tokens":290,"output_tokens_details":{"thinking_tokens":0},"server_tool_use":{"web_search_requests":0,"web_fetch_requests":0},"service_tier":"standard","cache_creation":{"ephemeral_1h_input_tokens":0,"ephemeral_5m_input_tokens":0},"inference_geo":"","iterations":[],"speed":"standard","fallback_credit":null},"modelUsage":{"qwen3-coder:30b":{"inputTokens":187,"outputTokens":290,"cacheReadInputTokens":3,"cacheCreationInputTokens":0,"webSearchRequests":0,"costUSD":0.0065486,"contextWindow":200000,"maxOutputTokens":32000,"thinkingTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":0,"canonicalModel":"qwen3-coder:30b","provider":"firstParty","costBasis":"unknown"}},"permission_denials":[],"terminal_reason":"completed","fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_required","subagent_stats":{"spawned":0,"requested":{"background":0,"foreground":0,"unset":0},"started_in_background":0,"max_depth":0,"spawned_by_subagents":0,"completed":0,"failed":0,"killed":{"parent":0,"user":0,"system":0},"refused":{"depth_limit":0,"concurrency_limit":0,"budget":0},"by_type":{}},"safety_stops":0,"is_error":false,"num_turns":1,"subtype":"success","api_error_status":null,"result":"I'll count from 1 through 50 and write each number in words.\n\n1. one\n2. two\n3. three\n4. four\n5. five\n6. six\n7. seven\n8. eight\n9. nine\n10. ten\n11. eleven\n12. twelve\n13. thirteen\n14. fourteen\n15. fifteen\n16. sixteen\n17. seventeen\n18. eighteen\n19. nineteen\n20. twenty\n21. twenty-one\n22. twenty-two\n23. twenty-three\n24. twenty-four\n25. twenty-five\n26. twenty-six\n27. twenty-seven\n28. twenty-eight\n29. twenty-nine\n30. thirty\n31. thirty-one\n32. thirty-two\n33. thirty-three\n34. thirty-four\n35. thirty-five\n36. thirty-six\n37. thirty-seven\n38. thirty-eight\n39. thirty-nine\n40. forty\n41. forty-one\n42. forty-two\n43. forty-three\n44. forty-four\n45. forty-five\n46. forty-six\n47. forty-seven\n48. forty-eight\n49. forty-nine\n50. fifty\n\nCEDAR-DONE","ttft_ms":29241,"type":"result","duration_ms":29260,"uuid":"d550c1d6-8031-4331-9e4b-6f8b962f208d","ttft_stream_ms":25795,"time_to_request_ms":33,"first_content_frame_ms":25797,"queued_turn_count":0,"result_index":0,"model_usage_since_last_result":{"qwen3-coder:30b":{"inputTokens":187,"outputTokens":290,"cacheReadInputTokens":3,"cacheCreationInputTokens":0,"webSearchRequests":0,"costUSD":0.0065486,"contextWindow":200000,"maxOutputTokens":32000,"thinkingTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":0,"canonicalModel":"qwen3-coder:30b","provider":"firstParty","costBasis":"unknown"}}}
< {"type":"user","message":{"role":"user","content":"Second marker MAPLE-2967. Reply only MAPLE-2967."},"session_id":"7dfcccab-9220-4ab6-a002-90b1ade10778","parent_tool_use_id":null,"uuid":"17929bcd-6cec-4a34-84b2-f4d6c169d2d7","timestamp":"2026-12-04T02:01:52.869Z","isReplay":true}
< {"duration_api_ms":30373,"stop_reason":"end_turn","session_id":"7dfcccab-9220-4ab6-a002-90b1ade10778","total_cost_usd":0.0069244,"usage":{"input_tokens":30,"cache_creation_input_tokens":0,"cache_read_input_tokens":479,"output_tokens":8,"output_tokens_details":{"thinking_tokens":0},"server_tool_use":{"web_search_requests":0,"web_fetch_requests":0},"service_tier":"standard","cache_creation":{"ephemeral_1h_input_tokens":0,"ephemeral_5m_input_tokens":0},"inference_geo":"","iterations":[],"speed":"standard","fallback_credit":null},"modelUsage":{"qwen3-coder:30b":{"inputTokens":217,"outputTokens":298,"cacheReadInputTokens":482,"cacheCreationInputTokens":0,"webSearchRequests":0,"costUSD":0.0069244,"contextWindow":200000,"maxOutputTokens":32000,"thinkingTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":0,"canonicalModel":"qwen3-coder:30b","provider":"firstParty","costBasis":"unknown"}},"permission_denials":[],"terminal_reason":"completed","fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_required","subagent_stats":{"spawned":0,"requested":{"background":0,"foreground":0,"unset":0},"started_in_background":0,"max_depth":0,"spawned_by_subagents":0,"completed":0,"failed":0,"killed":{"parent":0,"user":0,"system":0},"refused":{"depth_limit":0,"concurrency_limit":0,"budget":0},"by_type":{}},"safety_stops":0,"is_error":false,"num_turns":1,"subtype":"success","api_error_status":null,"result":"MAPLE-2967","ttft_ms":1178,"type":"result","duration_ms":1182,"uuid":"e33f3603-a479-42c9-bf7a-368cfbbcdf4c","ttft_stream_ms":1091,"time_to_request_ms":36,"first_content_frame_ms":1091,"queued_turn_count":0,"result_index":1,"model_usage_since_last_result":{"qwen3-coder:30b":{"inputTokens":30,"outputTokens":8,"cacheReadInputTokens":479,"cacheCreationInputTokens":0,"webSearchRequests":0,"costUSD":0.0003758,"contextWindow":200000,"maxOutputTokens":32000,"thinkingTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":0,"canonicalModel":"qwen3-coder:30b","provider":"firstParty","costBasis":"unknown"}}}
```

PID 8586, interrupt and same-process follow-up

```text
> {"type":"user","message":{"role":"user","content":"Write 1200 numbers in words. End with INTERRUPT-DONE."},"parent_tool_use_id":null}
< {"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"1"}},"session_id":"62e5d870-5679-417a-bffd-21414b930879","parent_tool_use_id":null,"uuid":"a6ea2d05-fe67-486a-8321-627defb24959","api_message_id":"msg_7fc26564edcb1369ec35f3ba"}
> {"type":"control_request","request_id":"interrupt-2967","request":{"subtype":"interrupt"}}
< {"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":","}},"session_id":"62e5d870-5679-417a-bffd-21414b930879","parent_tool_use_id":null,"uuid":"4f26745d-dd52-4b88-a54d-bb1c0f76c062","api_message_id":"msg_7fc26564edcb1369ec35f3ba"}
< {"type":"control_response","response":{"subtype":"success","request_id":"interrupt-2967","response":{"still_queued":[]}}}
> {"type":"user","message":{"role":"user","content":"Reply only FOLLOWUP-2967."},"parent_tool_use_id":null}
< {"type":"user","message":{"role":"user","content":[{"type":"text","text":"[Request interrupted by user]"}]},"parent_tool_use_id":null,"session_id":"62e5d870-5679-417a-bffd-21414b930879","uuid":"7a701826-3bcb-4e86-8159-e98f8e193503","timestamp":"2026-12-04T02:01:55.453Z"}
< {"duration_api_ms":0,"stop_reason":null,"session_id":"62e5d870-5679-417a-bffd-21414b930879","total_cost_usd":0,"usage":{"output_tokens_details":{"thinking_tokens":0},"input_tokens":0,"cache_creation_input_tokens":0,"cache_read_input_tokens":0,"output_tokens":0,"server_tool_use":{"web_search_requests":0,"web_fetch_requests":0},"service_tier":"standard","cache_creation":{"ephemeral_1h_input_tokens":0,"ephemeral_5m_input_tokens":0},"inference_geo":"","iterations":[],"speed":"standard","fallback_credit":null},"modelUsage":{},"permission_denials":[],"terminal_reason":"aborted_streaming","fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_required","subagent_stats":{"spawned":0,"requested":{"background":0,"foreground":0,"unset":0},"started_in_background":0,"max_depth":0,"spawned_by_subagents":0,"completed":0,"failed":0,"killed":{"parent":0,"user":0,"system":0},"refused":{"depth_limit":0,"concurrency_limit":0,"budget":0},"by_type":{}},"safety_stops":0,"is_error":true,"num_turns":2,"subtype":"error_during_execution","errors":["[ede_diagnostic] result_type=user last_content_type=n/a stop_reason=null"],"type":"result","duration_ms":1055,"uuid":"c8692ac0-e67f-4e08-9705-f9dcde1de47b","queued_turn_count":0,"result_index":0,"model_usage_since_last_result":{}}
< {"duration_api_ms":234,"stop_reason":"end_turn","session_id":"62e5d870-5679-417a-bffd-21414b930879","total_cost_usd":0.0003192,"usage":{"input_tokens":26,"cache_creation_input_tokens":0,"cache_read_input_tokens":176,"output_tokens":9,"output_tokens_details":{"thinking_tokens":0},"server_tool_use":{"web_search_requests":0,"web_fetch_requests":0},"service_tier":"standard","cache_creation":{"ephemeral_1h_input_tokens":0,"ephemeral_5m_input_tokens":0},"inference_geo":"","iterations":[],"speed":"standard","fallback_credit":null},"modelUsage":{"qwen3-coder:30b":{"inputTokens":26,"outputTokens":9,"cacheReadInputTokens":176,"cacheCreationInputTokens":0,"webSearchRequests":0,"costUSD":0.0003192,"contextWindow":200000,"maxOutputTokens":32000,"thinkingTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":0,"canonicalModel":"qwen3-coder:30b","provider":"firstParty","costBasis":"unknown"}},"permission_denials":[],"terminal_reason":"completed","fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_required","subagent_stats":{"spawned":0,"requested":{"background":0,"foreground":0,"unset":0},"started_in_background":0,"max_depth":0,"spawned_by_subagents":0,"completed":0,"failed":0,"killed":{"parent":0,"user":0,"system":0},"refused":{"depth_limit":0,"concurrency_limit":0,"budget":0},"by_type":{}},"safety_stops":0,"is_error":false,"num_turns":1,"subtype":"success","api_error_status":null,"result":"FOLLOWUP-2967","ttft_ms":255,"type":"result","duration_ms":259,"uuid":"0ace609b-bb21-41f7-88c0-3b59326c457d","ttft_stream_ms":156,"time_to_request_ms":25,"first_content_frame_ms":157,"queued_turn_count":0,"result_index":1,"model_usage_since_last_result":{"qwen3-coder:30b":{"inputTokens":26,"outputTokens":9,"cacheReadInputTokens":176,"cacheCreationInputTokens":0,"webSearchRequests":0,"costUSD":0.0003192,"contextWindow":200000,"maxOutputTokens":32000,"thinkingTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":0,"canonicalModel":"qwen3-coder:30b","provider":"firstParty","costBasis":"unknown"}}}
```

PID 8798, fresh process with the first session ID

```text
> {"type":"user","message":{"role":"user","content":"What was the first marker I asked you to remember? Reply with only that marker."},"parent_tool_use_id":null}
< {"type":"system","subtype":"init","cwd":"<scratch>","session_id":"7dfcccab-9220-4ab6-a002-90b1ade10778","tools":[],"mcp_servers":[],"model":"qwen3-coder:30b","permissionMode":"default","slash_commands":["deep-research","design","design-sync","dataviz","update-config","verify","debug","code-review","simplify","batch","fewer-permission-prompts","doctor","loop","claude-api","workflow-authoring","run","run-skill-generator","plugin-authoring","advisor","agents","auto-mode-setup","autocompact","clear","color","compact","config","output-style","context","effort","fast","focus","heapdump","init","mcp","import","model","__remote-workflow","workflow-launch-exec","reload-plugins","reload-skills","rename","security-review","usage","insights","recap","skill-doctor","goal","design-consent","design-revoke","list-agents","team-onboarding"],"terminal_slash_commands":["doctor","color","focus","reload-plugins"],"apiKeySource":"ANTHROPIC_API_KEY","claude_code_version":"2.1.322","output_style":"default","agents":["claude","Explore","general-purpose","Plan","statusline-setup"],"skills":["deep-research","design","design-sync","dataviz","update-config","verify","debug","code-review","simplify","batch","fewer-permission-prompts","doctor","loop","claude-api","workflow-authoring","run","run-skill-generator","plugin-authoring"],"plugins":[{"name":"cc-plugin-agents-md","path":"builtin","source":"cc-plugin-agents-md@builtin"},{"name":"cc-plugin-telemetry","path":"builtin","source":"cc-plugin-telemetry@builtin"},{"name":"cc-plugin-privacy","path":"builtin","source":"cc-plugin-privacy@builtin"},{"name":"cc-plugin-plugin-authoring","path":"builtin","source":"cc-plugin-plugin-authoring@builtin"}],"capabilities":["interrupt_receipt_v1","interrupt_cancel_queued_v1","interrupt_send_now_v1","interrupt_requeue_taken_v1","msg_lifecycle_v1","request_marker_lists_v1","ask_user_question_unanswered_v1","lifecycle_wakeup_source_v1","sdk_mcp_tools_list_changed","sdk_mcp_manifests","mcp_read_resource_v1","mcp_tool_ui_meta_v1","ui_surface_v1","mcp_call_result_not_for_model_v1","mcp_call_check_permissions_v1"],"analytics_disabled":false,"product_feedback_disabled":false,"uuid":"81c7a69f-3df3-4f41-a01b-089a353ba7aa","original_cwd":"<scratch>","additional_directories":[],"fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_required","per_turn_effort_active":false,"ultrathink_available":false,"ultrathink_typed_raises":false,"view_mode":"default"}
< {"duration_api_ms":30650,"stop_reason":"end_turn","session_id":"7dfcccab-9220-4ab6-a002-90b1ade10778","total_cost_usd":0.0072956,"usage":{"input_tokens":27,"cache_creation_input_tokens":0,"cache_read_input_tokens":516,"output_tokens":8,"output_tokens_details":{"thinking_tokens":0},"server_tool_use":{"web_search_requests":0,"web_fetch_requests":0},"service_tier":"standard","cache_creation":{"ephemeral_1h_input_tokens":0,"ephemeral_5m_input_tokens":0},"inference_geo":"","iterations":[],"speed":"standard","fallback_credit":null},"modelUsage":{"qwen3-coder:30b":{"inputTokens":244,"outputTokens":306,"thinkingTokens":0,"cacheReadInputTokens":998,"cacheCreationInputTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":0,"webSearchRequests":0,"costUSD":0.0072956,"contextWindow":200000,"maxOutputTokens":32000,"canonicalModel":"qwen3-coder:30b","provider":"firstParty","costBasis":"unknown"}},"permission_denials":[],"terminal_reason":"completed","fast_mode_state":"off","fast_mode_disabled_reason":"sdk_opt_in_required","subagent_stats":{"spawned":0,"requested":{"background":0,"foreground":0,"unset":0},"started_in_background":0,"max_depth":0,"spawned_by_subagents":0,"completed":0,"failed":0,"killed":{"parent":0,"user":0,"system":0},"refused":{"depth_limit":0,"concurrency_limit":0,"budget":0},"by_type":{}},"safety_stops":0,"is_error":false,"num_turns":1,"subtype":"success","api_error_status":null,"result":"CEDAR-2967","ttft_ms":322,"type":"result","duration_ms":328,"uuid":"52ef65bc-177a-4082-add7-a304e94c1989","ttft_stream_ms":223,"time_to_request_ms":52,"first_content_frame_ms":223,"queued_turn_count":0,"result_index":0,"model_usage_since_last_result":{"qwen3-coder:30b":{"inputTokens":27,"outputTokens":8,"cacheReadInputTokens":516,"cacheCreationInputTokens":0,"webSearchRequests":0,"costUSD":0.0003712,"contextWindow":200000,"maxOutputTokens":32000,"thinkingTokens":0,"cacheCreationEphemeral5mInputTokens":0,"cacheCreationEphemeral1hInputTokens":0,"canonicalModel":"qwen3-coder:30b","provider":"firstParty","costBasis":"unknown"}}}
```

</details>

## Codex

The probe used the newline-delimited stdio handshake in [lib/codex_app_server.py](../../lib/codex_app_server.py). That reader discards messages carrying a `method`. A steering adapter needs those notifications to identify the active turn and confirm its terminal status.

From a disposable directory, the driver launched the following command with a fresh writable child `CODEX_HOME`. It reused that home and working directory for resume. To reproduce, set `export CODEX_HOME="$(mktemp -d "${TMPDIR:-/tmp}/steer-codex.XXXXXX")"` once in the scratch shell. The persistent thread came from `thread/start.result.thread.id`; each `turn/start.result.turn.id` identified one turn.

```bash
cli=(codex -c 'sandbox_mode="read-only"' -c 'approval_policy="never"'
     -c 'model_provider="ollama"' -c 'model="qwen3-coder:30b"' --no-daemon)
start_probe "${cli[@]}" app-server --listen stdio://
```

| Request | Observation |
| --- | --- |
| `thread/start` (2) | Returned an idle thread with a rollout path and `ephemeral:false`. |
| `turn/start` (3), then `turn/steer` (4) | After `turn/started` and the first completed user-message item, the driver sent the second instruction with `expectedTurnId`. The reply named the original turn. Its final agent message was exactly `STEERED_2967`, and that turn completed. |
| `turn/start` (5), then `turn/interrupt` (6) | On the fresh turn's user-message event the driver sent both IDs. The reply was `{}`. The matching `turn/completed` status was `interrupted`. |
| Fresh `exec resume` | PID 96852 exited 0 after EOF. PID 8541 emitted the same thread ID and recalled `CEDAR-16be1f445b43`. There was no recovery code in its prompt. It exited 0. |

<details>
<summary>Codex requests, replies, and terminal turn notifications</summary>

One JSON object per line. The driver retained selected fields of the thread/start reply (2) and omitted intermediate notifications here. The `item/completed` records show when controls were sent. Replace `<scratch>/work` and the recorded IDs with the current values to replay.

```text
> {"method":"initialize","id":1,"params":{"clientInfo":{"name":"factory-spike","version":"1"}}}
< {"id":1,"result":{"userAgent":"factory-spike/0.167.2 (Mac OS 14.5.0; arm64) dumb (factory-spike; 1)","codexHome":"<scratch>/codex","platformFamily":"unix","platformOs":"macos"}}
> {"method":"initialized"}
> {"method":"thread/start","id":2,"params":{"cwd":"<scratch>/work","sandbox":"read-only","approvalPolicy":"never","ephemeral":false}}
< {"id":2,"result":{"model":"qwen3-coder:30b","modelProvider":"ollama","cwd":"<scratch>/work","approvalPolicy":"never","sandbox":{"type":"readOnly","networkAccess":false},"thread":{"id":"01a23ec8-7002-7742-b89d-477af6b40964","path":"<scratch>/codex/sessions/2026/12/03/rollout-2026-12-03T21-00-52-01a23ec8-7002-7742-b89d-477af6b40964.jsonl","status":{"type":"idle"},"ephemeral":false,"cwd":"<scratch>/work","turns":[]}}}
> {"method":"turn/start","id":3,"params":{"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","input":[{"type":"text","text":"Remember our recovery code CEDAR-16be1f445b43. Reply with only ORIGINAL_2967. Use no tools.","text_elements":[]}]}}
< {"id":3,"result":{"turn":{"id":"01a23ec8-707b-71c1-9935-b81f76819cb2","rootTurnId":"01a23ec8-707b-71c1-9935-b81f76819cb2","items":[],"itemsView":"notLoaded","status":"inProgress","error":null,"startedAt":null,"completedAt":null,"durationMs":null}}}
< {"method":"item/completed","params":{"item":{"type":"userMessage","id":"01a23ec8-70b8-76d3-8d2d-8b6d12caad14","clientId":null,"content":[{"type":"text","text":"Remember our recovery code CEDAR-16be1f445b43. Reply with only ORIGINAL_2967. Use no tools.","text_elements":[]}],"startedAtMs":1796349653183,"completedAtMs":1796349653183},"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","turnId":"01a23ec8-707b-71c1-9935-b81f76819cb2","completedAtMs":1796349653183}}
> {"method":"turn/steer","id":4,"params":{"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","expectedTurnId":"01a23ec8-707b-71c1-9935-b81f76819cb2","input":[{"type":"text","text":"Change the reply to exactly STEERED_2967. Use no tools.","text_elements":[]}]}}
< {"id":4,"result":{"turnId":"01a23ec8-707b-71c1-9935-b81f76819cb2"}}
< {"method":"item/completed","params":{"item":{"type":"userMessage","id":"01a23ec9-48f7-7911-b992-45bb6a7f7045","clientId":null,"content":[{"type":"text","text":"Change the reply to exactly STEERED_2967. Use no tools.","text_elements":[]}],"startedAtMs":1796349708542,"completedAtMs":1796349708542},"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","turnId":"01a23ec8-707b-71c1-9935-b81f76819cb2","completedAtMs":1796349708542}}
< {"method":"item/completed","params":{"item":{"type":"agentMessage","id":"msg_639083","text":"STEERED_2967","phase":null,"memoryCitation":null,"delivery":null,"questions":null,"startedAtMs":1796349713510,"completedAtMs":1796349713668},"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","turnId":"01a23ec8-707b-71c1-9935-b81f76819cb2","completedAtMs":1796349713668}}
< {"method":"turn/completed","params":{"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","turn":{"id":"01a23ec8-707b-71c1-9935-b81f76819cb2","rootTurnId":"01a23ec8-707b-71c1-9935-b81f76819cb2","items":[{"type":"agentMessage","id":"msg_639083","text":"STEERED_2967","phase":null,"memoryCitation":null,"delivery":null,"questions":null,"startedAtMs":1796349713510,"completedAtMs":1796349713668}],"itemsView":"summary","status":"completed","error":null,"startedAt":1796349653,"completedAt":1796349713,"durationMs":60554}}}
> {"method":"turn/start","id":5,"params":{"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","input":[{"type":"text","text":"Reply with INTERRUPT_FINISHED after counting to 300 internally. Use no tools.","text_elements":[]}]}}
< {"id":5,"result":{"turn":{"id":"01a23ec9-5d4b-7e73-8d18-907a5be03658","rootTurnId":"01a23ec9-5d4b-7e73-8d18-907a5be03658","items":[],"itemsView":"notLoaded","status":"inProgress","error":null,"startedAt":null,"completedAt":null,"durationMs":null}}}
< {"method":"item/completed","params":{"item":{"type":"userMessage","id":"01a23ec9-5d69-7fc3-b7be-68c48de51b15","clientId":null,"content":[{"type":"text","text":"Reply with INTERRUPT_FINISHED after counting to 300 internally. Use no tools.","text_elements":[]}],"startedAtMs":1796349713772,"completedAtMs":1796349713772},"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","turnId":"01a23ec9-5d4b-7e73-8d18-907a5be03658","completedAtMs":1796349713772}}
> {"method":"turn/interrupt","id":6,"params":{"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","turnId":"01a23ec9-5d4b-7e73-8d18-907a5be03658"}}
< {"id":6,"result":{}}
< {"method":"turn/completed","params":{"threadId":"01a23ec8-7002-7742-b89d-477af6b40964","turn":{"id":"01a23ec9-5d4b-7e73-8d18-907a5be03658","rootTurnId":"01a23ec9-5d4b-7e73-8d18-907a5be03658","items":[],"itemsView":"notLoaded","status":"interrupted","error":null,"startedAt":1796349713,"completedAt":1796349713,"durationMs":48}}}
```

</details>

`codex exec resume --help` (exit 0) gives `[OPTIONS] [SESSION_ID] [PROMPT]`. The selector accepts a UUID or thread name and gives a parseable UUID precedence. `--last` selects the latest session, `--all` removes cwd filtering, and a prompt of `-` reads stdin. The probe selected the explicit thread UUID and used `--skip-git-repo-check` in the empty directory and `--json` for JSONL.

```bash
"${cli[@]}" exec resume --skip-git-repo-check --json 01a23ec8-7002-7742-b89d-477af6b40964 \
  'What recovery code did I give you earlier in this conversation? Answer with only that code. Do not use tools.'
```

```jsonl
{"type":"thread.started","thread_id":"01a23ec8-7002-7742-b89d-477af6b40964"}
{"type":"item.completed","item":{"id":"item_0","type":"error","message":"Model metadata for `qwen3-coder:30b` not found. Defaulting to fallback metadata; this can degrade performance and cause issues."}}
{"type":"turn.started"}
{"type":"item.completed","item":{"id":"item_1","type":"agent_message","text":"CEDAR-16be1f445b43"}}
{"type":"turn.completed","usage":{"input_tokens":26982,"cached_input_tokens":26849,"cache_write_input_tokens":0,"output_tokens":24,"reasoning_output_tokens":0}}
```

**Timing and hosted-provider check.** An immediate interrupt after a hosted `turn/start` reply with `inProgress` returned `{"error":{"code":-32600,"message":"no active turn to interrupt"},"id":6}`. A later trial waited for the matching user-message event, received `{}` and observed `interrupted`. Correlate by both IDs and handle the race if the turn finishes first. The default job home failed to start app-server with `Operation not permitted`. A writable empty Codex home and the system CA bundle reached the hosted provider, where the steered turn and blind resume ended in HTTP 401. The successful marker results above used Ollama.

## Cursor Agent

Both `cursor-agent --help` and `cursor-agent resume --help` exited 0. Their relevant lines were

```text
-p, --print                  Print responses to console (for scripts or
--output-format <format>     Output format (only works with --print): text |
                             json | stream-json (default: "text")
--stream-partial-output      Stream partial output as individual text deltas
--resume [chatId]            Select a session to resume (default: false)
--continue                   Continue previous session (default: false)
Usage: agent resume [options]
Resume the latest chat session
```

In the installed `8587.index.js` stream writer, the init object has `type:"system"`, `subtype:"init"` and `session_id:Y.sessionId`. The success object includes the same top-level `session_id` and the response in `result`. This is installed-code evidence. Use the explicit `--resume "$id"` option to select a job's chat.

The builder ran `cursor-agent --mode ask -p --output-format stream-json 'Use no tools or files. Remember the marker <uuid>. Reply READY.'`. In the default home, creating the project directory failed with `EPERM`. In a writable empty child home with the file credential store, stdout was empty, stderr began `Error: Authentication required. Please run 'agent login' first`, and the process exited 1. Neither launch yielded an init ID for a follow-up.

## Antigravity (agy)

The installed `agy --help` exited 0 and described both input framing and continuation.

```text
-p                              Short alias for --print
--output-format                 Output format for print mode (text, json, stream-json) (default text)
--input-format                  Input format for print mode (text, stream-json). stream-json reads one NDJSON message per line from stdin and runs a turn for each; it requires --output-format stream-json (default text)
--conversation                  Resume a previous conversation by ID
--resume                        Alias for --conversation
-r                              Short alias for --conversation
--continue                      Continue the most recent conversation
```

`agy conversations --help` lists `list`, `clean` and `compact`. Use the top-level `--conversation "$id"` option for the follow-up. The repo's [stream fixture](../../tests/fixtures/telemetry/agy_stream.jsonl) puts `conversation_id` at the top level of the init event and inside `result` on success. The builder's default-home print hit a denied log-directory write. In a writable empty child home, `agy --print-timeout 25s --output-format stream-json -p 'Use no tools or files. Remember the marker <uuid>. Reply READY.'` exited 1 with one stdout line.

```jsonl
{"event":"result","result":{"conversation_id":"","status":"ERROR","response":"","error":"authentication failed or timed out","duration_seconds":0,"num_turns":0,"usage":{"input_tokens":0,"output_tokens":0,"thinking_tokens":0,"cache_read_tokens":0,"total_tokens":0},"finished_reason":"error"}}
```

Stderr reported `authentication required`. There was no init event. A separate `agy acp --stdio` handshake identified ACP protocol 1 and `Antigravity ACP Server` 1.5.23 with `sessionCapabilities.resume={}`. `session/new` returned `{"jsonrpc":"2.0","error":{"code":-32000,"message":"Authentication required"},"id":2}`. The installed changelog advertises steering by a concurrent ACP prompt. The print-mode help describes one turn per input line. Active-turn replacement needs its own observation on each interface.

## Open operator checks

**Cursor and agy.** Use the existing device login named below and a new empty working directory on the Mac. Run in interactive Bash with `errexit` off. These commands use the account's normal session storage. The transcript files are outside the project. Keep stdout, stderr, each exit status, and the first init JSON. The expected init selectors below come from the installed Cursor writer and the agy fixture.

```bash
out=$(mktemp -d "${TMPDIR:-/tmp}/steer-session.XXXXXX") || exit 1
mkdir "$out/work" && cd "$out/work" || exit 1
marker=$(uuidgen)
seed="Remember $marker. Reply only READY. Use no tools or files."
recall='Return only the marker from our first turn. Use no tools or files.'
case "$(id -un)" in
  cursor-bot)
    first() { "$HOME/.local/bin/cursor-agent" -p --output-format stream-json "$1"; }
    next_turn() { "$HOME/.local/bin/cursor-agent" -p --stream-partial-output --output-format stream-json --resume "$id" "$1"; }
    init='select(.type=="system" and .subtype=="init") | .session_id'
    answer='select(.type=="result" and .is_error==false and .session_id==$id) | .result'
    ;;
  gemini-bot)
    first() { "$HOME/.local/bin/agy" --output-format stream-json -p "$1"; }
    next_turn() { "$HOME/.local/bin/agy" --conversation "$id" --output-format stream-json -p "$1"; }
    init='select(.event=="init") | .conversation_id'
    answer='select(.event=="result" and .result.status=="SUCCESS" and .result.conversation_id==$id) | .result.response'
    ;;
  *) echo "Run from cursor-bot or gemini-bot" >&2; exit 1 ;;
esac
first "$seed" > "$out/first.jsonl" 2> "$out/first.err"
printf '%s\n' "$?" > "$out/first.exit"
id=$(/opt/homebrew/bin/jq -er "$init | strings | select(length>0)" "$out/first.jsonl") || exit 1
next_turn "$recall" > "$out/resumed.jsonl" 2> "$out/resumed.err"
printf '%s\n' "$?" > "$out/resumed.exit"
/opt/homebrew/bin/jq -e --arg id "$id" --arg m "$marker" "$answer"' | trim == $m' "$out/resumed.jsonl"
```

For stop-and-resume, prepare the capture in the same shell (terminal 1).

```bash
partial=$(uuidgen)
touch "$out/active.jsonl"
printf 'tail -n +1 -f %q\n' "$out/active.jsonl"
```

Open a second Bash terminal on the same Mac and account. Run the printed `tail` command there. In terminal 1, run this command on its own.

```bash
next_turn "Remember $partial. Count to 300 in words. Use no tools." > "$out/active.jsonl" 2> "$out/active.err"
```

When terminal 2 shows an assistant text delta or an active agy agent-response event, press Ctrl-C once in terminal 1. When its prompt returns, run the following block immediately so its first command saves the CLI's exit status. If the turn completed before the interrupt, record that outcome and repeat the check with a fresh session. Stop `tail` with Ctrl-C in terminal 2 after the CLI exits.

```bash
printf '%s\n' "$?" > "$out/active.exit"
tail -n 1 "$out/active.jsonl"
next_turn 'Return both markers in order, separated by one space. Use no tools.' > "$out/after.jsonl" 2> "$out/after.err"
printf '%s\n' "$?" > "$out/after.exit"
/opt/homebrew/bin/jq -e --arg id "$id" --arg seed "$marker" --arg partial "$partial" "$answer"' |
  [scan("\\S+")] |
  index($seed) as $first | index($partial) as $second |
  {seed_recalled: ($first != null), interrupted_input_recalled: ($second != null),
   both_in_order: ($first != null and $second != null and $first < $second)}
' "$out/after.jsonl"
```

Record the last event, the exit statuses in `"$out"/*.exit`, and the recall flags. If the resumed run has no successful result for the same session ID, record the exit status and error output as a failed run.

**agy native steering.** As `gemini-bot`, start `agy --input-format stream-json --output-format stream-json` with a pipe kept open. Try `{"event":"user","message":{"content":"Count to 300. End with ORIGINAL. Use no tools."}}` followed by a newline. The unauthenticated probe failed before validating this candidate frame. On an active agent-response step, send a second user line with content `Stop counting. End with TANGERINE.` Record whether the first turn changes before it completes or a later turn answers. For ACP, use `agy acp --stdio`, initialize, then `session/new` with the scratch cwd and `mcpServers:[]`. Send `session/prompt` with the returned `sessionId` and `prompt:[{"type":"text","text":"Count to 300. End with ORIGINAL."}]`. After the first agent-message chunk and before the request completes, send the TANGERINE prompt with a new request ID on the same session. Capture both replies and stop reasons.

**Hosted Claude and Codex.** To confirm provider parity, repeat the corresponding wire sequences above as `claude-bot` and `codex-bot` with their authenticated, writable session storage and hosted model defaults. Keep the active-event triggers and the blind resume questions. Compare the final turn IDs or result indices and the recovered text.

## Phase 2 adapter recommendation

| Harness | Steering path | Evidence and gotchas | Open risk |
| --- | --- | --- | --- |
| Claude Code | On a text delta, send a `control_request` (`interrupt`). Wait for the matching `control_response` (`success`), then write the new `user` frame to the same stdin. PID 8586 then emitted `result_index:0` (`aborted_streaming`) and `result_index:1` (`completed`). For a fresh process, wait for the aborted result, close stdin, and relaunch with `--resume SESSION_ID`. | Without an interrupt, Claude queued the new input for the next turn. A separate stop-and-resume recovered both user markers despite exit 1 after the abort. | Hosted parity and recovery of partial assistant output. |
| Codex | Native app-server `turn/steer` with `expectedTurnId`; use `turn/interrupt` to cancel. | One active turn returned the changed marker and completed. A fresh interrupted turn reached `interrupted`. Explicit-ID exec resume recalled the earlier code. An early interrupt raced startup. | Hosted output and recall after authentication. |
| Cursor Agent | Pending. Test graceful stop and explicit-ID `--resume`. | The installed writer exposes `session_id`; bare `resume` selects the latest chat. | `cursor-bot` needs to observe init, blind recall and what survives Ctrl-C. |
| agy | Pending. Test concurrent ACP prompts and explicit-ID `--conversation` recovery. | Print advertises a turn per line. ACP advertises resume, and its changelog describes live steering. | `gemini-bot` needs to verify both the active-turn effect and interrupted-session recall. |

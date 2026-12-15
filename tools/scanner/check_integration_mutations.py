#!/usr/bin/env python3
"""Run each unsafe regression only in an isolated temporary source copy."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

SOURCE = Path(__file__).parent
MUTATIONS = (
    ('I1_payload_fingerprint',
     '_fact_fingerprint=fact_fingerprint(original)',
     '_fact_fingerprint=fact_fingerprint(bounded)',
     'test_scanner_integration.IntegrationTests.test_payload_only_update_is_new_effect_and_never_stores_payload'),
    ('I2_aggregate_questions',
     "                if messages:\n                    event['attention_partitioned']=True",
     "                if False:\n                    event['attention_partitioned']=True",
     'test_scanner_integration.IntegrationTests.test_batch_and_separate_polls_have_same_independent_ids'),
    ('I3_terminal_stdout',
     "'text':'Attention requires review'})\n            self._notified.add(fx)",
     "'text':self.native.tail[-1]})\n            self._notified.add(fx)",
     'test_scanner_integration.IntegrationTests.test_stdout_never_carries_terminal_or_instruction_text'),
    ('I4_no_restart_replay',
     "        self._recover()",
     "        self._recover()\n        self._notified.update(e['effect_id'] for e in self.state.data['pending'].values())",
     'test_scanner_integration.IntegrationTests.test_crash_before_stdout_replays_same_effect_without_new_fact'),
    ('R1_drop_status_body',
     "item_label=classify(str(message.get('body') or ''),{**meta,'agentWait':None},[message])",
     "item_label=classify('',{**meta,'agentWait':None},[message])",
     'test_scanner_review_regressions.ReviewRegressionTests.test_main_status_body_questions_and_blockers_remain_durable_after_restart'),
    ('R2_leak_main_summary',
     '                mon.tick()  # diagnostics stay in ticks.jsonl/latest.json, never stdout',
     "                report=mon.tick()\n                print(json.dumps({'coverage':report['coverage']}),flush=True)",
     'test_scanner_review_regressions.ReviewRegressionTests.test_actual_main_stdout_contains_only_minimal_notifications'),
    ('R3_drop_live_replay',
     '            if fx in self._notified and now-self._notification_last.get(fx,now)<replay_seconds: continue',
     '            if fx in self._notified: continue',
     'test_scanner_review_regressions.ReviewRegressionTests.test_actual_main_recovers_lost_stdout_without_restart_and_reader_acts_once'),
    ('R4_reopen_resolved',
     "        if entry['stage']=='resolved': raise ValueError('cannot_enqueue_resolved_effect')",
     '        # mutation: reopen a resolved effect',
     'test_scanner_review_regressions.ReviewRegressionTests.test_resolved_enqueue_fails_before_owner_attempt_or_state_change'),
    ('R5_remove_output_cap',
     "        self._notification_budget=max(1,min(int(self.config.get('notification_limit_per_tick',100)),100))",
     "        self._notification_budget=max(1,int(self.config.get('notification_limit_per_tick',100)))",
     'test_scanner_review_regressions.ReviewRegressionTests.test_actual_main_clamps_notification_cap_to_100'),
    ('R6_remove_repeat_floor',
     "        replay_seconds=max(30.0,min(float(self.config.get('notification_replay_seconds',60)),300.0))",
     "        replay_seconds=float(self.config.get('notification_replay_seconds',60))",
     'test_scanner_review_regressions.ReviewRegressionTests.test_actual_main_clamps_repeat_interval_and_unknown_action_does_not_repeat'),

    ('C1_no_menu_classifier',
     "    if menu_fallback and question_menu(text): return result('possible_question_menu','question',False,True)",
     '    # mutation: no menu fallback',
     'test_claude_question.ClaudeQuestionTests.test_observed_menu_with_or_without_tool_marker'),
    ('C2_ordinary_list_is_menu',
     "    if not final or not FREE.fullmatch(final[2]): return None",
     '    if not final: return None',
     'test_claude_question.ClaudeQuestionTests.test_ordinary_and_historical_text_is_not_a_menu_question',
     'claude_question.py'),
    ('C3_drop_question_episode',
     "            menu_qid=digest([key,'claude-question-menu',menu_fp,menu_sequence]) if menu_observed else None",
     "            menu_qid=digest([key,'claude-question-menu',menu_fp]) if menu_observed else None",
     'test_claude_question.ClaudeQuestionTests.test_monitor_stream_menu_dedup_clear_new_question_and_restart'),
    ('C4_text_is_hard_wait',
     "    if menu_fallback and question_menu(text): return result('possible_question_menu','question',False,True)",
     "    if question_menu(text): return result('possible_question_menu','question',True,False)",
     'test_claude_question.ClaudeQuestionTests.test_observed_menu_with_or_without_tool_marker'),

    ('C5_ignore_observed_blank_screen',
     "            elif verified_menu and (result.get('screen_empty') or (text.strip() and not menu_repaint(text))):",
     "            elif verified_menu and text.strip() and not menu_repaint(text):",
     'test_claude_question.ClaudeQuestionTests.test_observed_blank_screen_ends_episode_but_empty_stream_does_not'),
    ('C6_history_three_line_window',
     '    context = prefix',
     '    context = prefix[-3:]',
     'test_claude_question.ClaudeQuestionTests.test_history_heading_beyond_three_lines_is_not_current_question',
     'claude_question.py'),
    ('C7_forget_question_before_marker',
     "    canonical = json.dumps([question, options], ensure_ascii=False, separators=(',', ':')).encode()",
     "    canonical = json.dumps(['', options], ensure_ascii=False, separators=(',', ':')).encode()",
     'test_claude_question.ClaudeQuestionTests.test_question_before_tool_marker_changes_monitor_identity',
     'claude_question.py'),

    ('C8_reclassify_screen_delta_menu',
     "menu_fallback=result.get('source')!='screen')\n            wait_info=",
     "menu_fallback=True)\n            wait_info=",
     'test_claude_question.ClaudeQuestionTests.test_screen_documentation_delta_cannot_bypass_full_snapshot'),
    ('C9_reclassify_screen_delta_with_inbox',
     "terminal_label=classify(text,meta,[],menu_fallback=result.get('source')!='screen')",
     'terminal_label=classify(text,meta,[])',
     'test_claude_question.ClaudeQuestionTests.test_screen_documentation_delta_cannot_bypass_full_snapshot'),

)


def main():
    for mutation in MUTATIONS:
        name, before, after, test = mutation[:4]
        filename = mutation[4] if len(mutation) > 4 else 'scanner_v31.py'
        with tempfile.TemporaryDirectory(prefix='scanner-mutation-') as directory:
            target = Path(directory)
            for source in SOURCE.glob('*.py'):
                shutil.copyfile(source, target / source.name)
            scanner = target / filename
            text = scanner.read_text()
            if text.count(before) != 1:
                raise RuntimeError(f'{name}: mutation must match exactly once')
            scanner.write_text(text.replace(before, after))
            result = subprocess.run(
                [sys.executable, '-m', 'unittest',
                 test, '-q'],
                cwd=target, capture_output=True, text=True, timeout=30)
            # A red assertion is evidence; import/runtime errors do not count.
            if result.returncode != 1 or 'AssertionError' not in result.stderr or 'ERROR:' in result.stderr:
                print(result.stdout + result.stderr)
                raise RuntimeError(f'{name}: expected assertion-red, rc={result.returncode}')
            print(f'{name}: assertion RED (rc=1)')
    result = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', str(SOURCE),
                             '-p', 'test_*.py', '-q'], timeout=60)
    if result.returncode:
        raise SystemExit(result.returncode)
    print(f'{len(MUTATIONS)}/{len(MUTATIONS)} mutation assertions RED; unmodified scanner suite GREEN')


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Warn orchestrators about direct product edits, without blocking tools."""
import json
import os
import re
import sys
from pathlib import Path

from coordinator_budget import agent_id_of


def has_subagent_marker(*containers):
    def has_id(obj, keys):
        return isinstance(obj, dict) and any(isinstance(obj.get(k), str) and obj[k] for k in keys)

    keys = ('agent_id', 'agentId', 'parentConversationId', 'parent_conversation_id')
    return any(has_id(c, keys) or any(has_id(c.get(k), ('id', 'agent_id', 'agentId'))
                                      for k in ('agent', 'subagent'))
               for c in containers if isinstance(c, dict))


def main():
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            return
        call = data.get('toolCall')
        agy = isinstance(call, dict) or os.environ.get('HW_HOOK_FORMAT') == 'antigravity'
        call = call if isinstance(call, dict) else {}

        def emit(warning=None):
            if agy:
                response = {'decision': 'allow'}
                if warning:
                    response['reason'] = warning
            elif warning and name == 'apply_patch':
                response = {'systemMessage': warning}
            elif warning:
                response = {'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'additionalContext': warning}}
            else:
                return
            print(json.dumps(response), flush=True)

        name = call.get('name') if agy else data.get('tool_name')
        tool_input = data.get('tool_input')
        nested_id = has_subagent_marker(data, tool_input, call.get('args'))
        if os.environ.get('HW_ROLE') != 'coordinator' or agent_id_of(data) or nested_id:
            emit()
            return
        if name not in {'Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'apply_patch', 'write_file', 'edit_file',
                        'write_to_file', 'replace_file_content', 'multi_replace_file_content'}:
            emit()
            return
        args = call.get('args') if agy else data.get('tool_input')
        paths = []
        if isinstance(args, dict):
            paths.extend(args[k] for k in ('file_path', 'path', 'Path', 'TargetFile') if isinstance(args.get(k), str))
            patch = next((args[k] for k in ('command', 'input', 'patch') if isinstance(args.get(k), str)), '')
        else:
            patch = args if isinstance(args, str) else ''
        if name == 'apply_patch' and isinstance(patch, str):
            paths.extend(re.findall(r'^\*\*\* (?:Update|Add|Delete) File: (.+)$', patch, re.MULTILINE))
        roots = os.environ.get('HW_PRODUCT_ROOTS') or str(Path.home() / 'Dev')
        roots = [Path(root).expanduser().resolve() for root in roots.split(os.pathsep) if root]
        for raw in paths:
            path = Path(raw).expanduser().resolve()
            root = next((root for root in roots if path == root or root in path.parents), None)
            if root is None:
                continue
            parts = path.relative_to(root).parts
            if (path.name in {'SPEC.md', 'CONTEXT.md', 'GLOSSARY.md'} or path.name.startswith('BRIEF-')
                    or '.ask' in parts or '.scratch' in parts
                    or any(parts[i:i+2] in (('docs', 'adr'), ('docs', 'grill')) for i in range(len(parts) - 1))):
                continue
            emit('Orchestrator: delegate product edits to a worker where appropriate.')
            return
        emit()
    except Exception:
        pass


if __name__ == '__main__':
    main()

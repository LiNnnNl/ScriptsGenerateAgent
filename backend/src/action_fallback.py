"""Resolve optional animation IDs against the actual posture-specific catalog."""

import re

from .resource_loader import ACTION_POSTURE_LABELS, POSTURE_TRANSITION_TARGETS


NEUTRAL_ACTIONS = {
    'standing': 'Standing Normal',
    'sitting': 'sitting_turn_head1.fbx',
    'kneeling': 'kneeling_idle.fbx',
}
GESTURES = {
    '笑': ('laugh', 'smile', 'happy'), '点头': ('nod', 'agree'), '摇头': ('shake', 'deny'),
    '打招呼': ('greet', 'greeting', 'wave'), '挥手': ('wave', 'greeting'),
    '争执': ('argue', 'arguing', 'angry'), '抱胸': ('cross', 'arms'),
    '转头': ('turn', 'head'), '看向': ('turn', 'head', 'look'), '鼓掌': ('clap',),
}
LOCOMOTION = re.compile(r'(?:^|_)(?:walk|run|strafe|jump|dance|climb|crawl|fall|sit_down|kneel_down|stand_up)(?:$|_)|root[ _-]motion', re.I)


def action_family(value):
    if not isinstance(value, str):
        return ()
    tokens = re.findall(r'[^\W\d_]+', value.casefold().removesuffix('.fbx'))
    return tuple(token.removesuffix('s') if len(token) > 3 and token.isascii() and not token.endswith('ss') else token
                 for token in tokens if token not in ACTION_POSTURE_LABELS)


class ActionCatalog:
    def __init__(self, actions):
        self.by_id = {action.action_id: action for action in actions}

    def compatible(self, action_id, state):
        action = self.by_id.get(action_id) if isinstance(action_id, str) else None
        return action if action is not None and state in action.compatible_states else None

    def replacement(self, action_id, state, description=''):
        candidates = [action for action in self.by_id.values() if state in action.compatible_states
                      and action.action_id not in POSTURE_TRANSITION_TARGETS
                      and not LOCOMOTION.search('_'.join(action_family(action.action_id)))]
        family = action_family(action_id)
        for action in candidates:
            if family and action_family(action.action_id) == family:
                return action

        words = set(family) | set(action_family(description))
        for phrase, hints in GESTURES.items():
            if phrase in description:
                words.update(hints)
        # Match against IDs first. Descriptions alone often share incidental verbs.
        if candidates:
            def rank(action):
                id_words = set(action_family(action.action_id))
                return (len(words & id_words), len(words & set(action_family(action.description))))

            closest = max(candidates, key=rank)
            if rank(closest) > (0, 0):
                return closest
        return self.compatible(NEUTRAL_ACTIONS.get(state), state)


def repair_optional_actions(script, actions):
    """Repair resource choices before the contract gate, without changing posture or story."""
    if not isinstance(script, list):
        return []
    catalog = ActionCatalog(actions)
    warnings = []
    for act_index, act in enumerate(script):
        if not isinstance(act, dict):
            continue
        for event_index, event in enumerate(act.get('scene') or []):
            if not isinstance(event, dict) or not isinstance(event.get('actions'), list):
                continue
            retained = []
            for entry in event['actions']:
                if not isinstance(entry, dict):
                    retained.append(entry)
                    continue
                requested, state = entry.get('action'), entry.get('state')
                if (not isinstance(requested, str) or state not in ACTION_POSTURE_LABELS
                        or requested in POSTURE_TRANSITION_TARGETS or entry.get('then-interact') is not None
                        or catalog.compatible(requested, state)):
                    retained.append(entry)
                    continue
                description = str(entry.get('motion_detail') or '').strip()
                replacement = catalog.replacement(requested, state, description or str(event.get('shot_description') or ''))
                entry['action'] = replacement.action_id if replacement else ''
                if replacement or description:
                    retained.append(entry)
                if replacement or requested:
                    location = f'第 {act_index + 1} 幕第 {event_index + 1} 个镜头'
                    outcome = f'改用「{replacement.action_id}」' if replacement else '保留画面与表演说明，动画待补'
                    warnings.append({'path': f'$[{act_index}].scene[{event_index}].actions', 'code': 'ACTION_FALLBACK',
                                     'message': f'{location}，{entry.get("character", "角色")} 的{ACTION_POSTURE_LABELS[state]}动作缺少可用资源，{outcome}。'})
            event['actions'] = retained
    return warnings

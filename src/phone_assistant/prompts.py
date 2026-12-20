"""Template-based prompt rendering loaded from packaged data with mandatory safety clauses.

Note: VIP and transfer code-word authorization are enforced outside the model in agent.py;
the code word is NEVER injected into the LLM prompt.
"""

from __future__ import annotations

from importlib import resources

from .config import AppConfig
from .safety import (
    hold_for_me_handoff_line,
    inbound_disclosure,
    mandatory_safety_block,
    outbound_disclosure,
    vip_inbound_disclosure,
)

LANG_NAMES = {
    "en": "English",
    "ko": "Korean",
    "es": "Spanish",
    "ja": "Japanese",
    "zh": "Chinese",
    "fr": "French",
    "de": "German",
}


def _lang_name(code: str) -> str:
    return LANG_NAMES.get(code.lower(), code)


def _read_template(cfg: AppConfig, filename: str) -> str:
    override = cfg.prompts_override_path()
    if override is not None:
        candidate = override / filename
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    return resources.files("phone_assistant").joinpath("prompt_templates", filename).read_text(encoding="utf-8")


def _inbound_language_rule(cfg: AppConfig) -> str:
    primary = _lang_name(cfg.owner.primary_language)
    if cfg.owner.secondary_language:
        secondary = _lang_name(cfg.owner.secondary_language)
        return f"Speak {primary}. If the caller speaks {secondary}, switch to {secondary}."
    return f"Speak {primary}."


def _outbound_language_rule(cfg: AppConfig, lang: str) -> str:
    target = _lang_name(lang or cfg.owner.primary_language)
    if cfg.owner.secondary_language and lang == cfg.owner.primary_language:
        secondary = _lang_name(cfg.owner.secondary_language)
        return f"Speak {target} unless they switch to {secondary}."
    return f"Speak {target} for the whole call."


def render_inbound_prompt(
    cfg: AppConfig,
    *,
    vip: str = "",
    learned_block: str = "",
) -> str:
    """Render inbound screening prompt with mandatory AI (+ recording if enabled) disclosure.

    Code word is intentionally excluded from the prompt (detected & redacted in code).
    """
    owner = cfg.owner
    rec = cfg.storage.recording_enabled
    if vip:
        vip_say = vip_inbound_disclosure(owner.name, owner.pronoun_possessive, recording_enabled=rec)
        opening = (
            f'This caller is on {owner.name}\'s VIP list as "{vip}". '
            f'Greet them warmly by saying: "{vip_say}" '
            f'and keep them company while the system connects {owner.name}.'
        )
    else:
        disc = inbound_disclosure(owner.name, owner.pronoun_possessive, recording_enabled=rec)
        opening = f'Start by saying: "{disc}"'

    body = _read_template(cfg, "inbound.txt").format(
        owner_name=owner.name,
        subj_pronoun=owner.pronoun_subject,
        obj_pronoun=owner.pronoun_object,
        possessive=owner.pronoun_possessive,
        language_rule=_inbound_language_rule(cfg),
        opening=opening,
        code_rule="",
    )
    return body.rstrip() + "\n" + mandatory_safety_block(owner.name, recording_enabled=rec) + learned_block


def render_outbound_prompt(
    cfg: AppConfig,
    *,
    callee: str,
    task: str,
    lang: str = "en",
    out_mode: str = "task",
    learned_block: str = "",
) -> str:
    """Render outbound prompt for either 'task' or silent 'hold_for_me' mode.

    Outbound recording is unsupported/off in this preview, so recording_enabled is ALWAYS False here.
    """
    owner = cfg.owner
    eff_lang = lang or owner.primary_language

    if out_mode == "hold_for_me":
        handoff = hold_for_me_handoff_line(
            owner.name, owner.native_name, lang=eff_lang, recording_enabled=False
        )
        body = _read_template(cfg, "outbound_hold.txt").format(
            owner_name=owner.name,
            callee=callee,
            task=task,
            language_rule=_outbound_language_rule(cfg, eff_lang),
            handoff_line=handoff,
        )
    else:
        disc = outbound_disclosure(
            owner.name, owner.native_name, lang=eff_lang, recording_enabled=False
        )
        body = _read_template(cfg, "outbound_task.txt").format(
            owner_name=owner.name,
            subj_pronoun=owner.pronoun_subject,
            obj_pronoun=owner.pronoun_object,
            possessive=owner.pronoun_possessive,
            callee=callee,
            task=task,
            language_rule=_outbound_language_rule(cfg, eff_lang),
            disclosure=disc,
        )
    return body.rstrip() + "\n" + mandatory_safety_block(owner.name, recording_enabled=False) + learned_block


def render_learner_rules(cfg: AppConfig) -> str:
    """Render learner system rules from packaged template."""
    owner = cfg.owner
    owner_display = f"{owner.name} ({owner.native_name})" if owner.native_name else owner.name
    return _read_template(cfg, "learner.txt").format(
        owner_name=owner.name,
        owner_display=owner_display,
        possessive=owner.pronoun_possessive,
    ).strip()

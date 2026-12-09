"""Generic developer mission templates (core, domain-free).

Domain examples (courses, podcasts, field work) live in
mission_queue/fabrica_flujos.py and examples/; this registry is the
upstream-friendly set: refactor, review, bugfix, migration, onboarding,
release. Each template instantiates through MissionTemplate, so the
6-state machine and producer!=verifier rule apply unchanged.
"""
from __future__ import annotations

from typing import Dict, List

from . import MissionTemplate

VERSION = "1"


def get_generic_templates() -> Dict[str, MissionTemplate]:
    return {
        "refactor-with-tests": MissionTemplate(
            template_id=f"tpl-refactor-with-tests-v{VERSION}",
            title="Refactor {{module}} with regression tests",
            objective_template=(
                "Map dependencies of '{{module}}', add regression tests, "
                "refactor in small steps, keep coverage >= {{coverage_pct}}%."),
            required_params=["module", "coverage_pct"],
            verification_checks=[
                "Regression tests existed before the refactor",
                "Full suite green after, coverage target met or waived in writing",
                "Diff reviewed by someone other than the producer"],
            default_owner="developer"),
        "review-pr": MissionTemplate(
            template_id=f"tpl-review-pr-v{VERSION}",
            title="Review PR {{pr_ref}}",
            objective_template=(
                "Review '{{pr_ref}}' for correctness, tests, security "
                "boundaries and docs; report findings by severity."),
            required_params=["pr_ref"],
            verification_checks=[
                "Every finding cites file and line",
                "No finding invented without reading the diff",
                "Approve/request-changes decision stated explicitly"],
            default_owner="reviewer"),
        "fix-bug": MissionTemplate(
            template_id=f"tpl-fix-bug-v{VERSION}",
            title="Fix bug {{bug_ref}}",
            objective_template=(
                "Reproduce '{{bug_ref}}' with a failing test, fix the root "
                "cause in '{{area}}', prove the test passes."),
            required_params=["bug_ref", "area"],
            verification_checks=[
                "Failing reproduction test recorded before the fix",
                "Root cause stated, not just symptom patched",
                "Regression suite green"],
            default_owner="developer"),
        "migration": MissionTemplate(
            template_id=f"tpl-migration-v{VERSION}",
            title="Migrate {{subject}} from {{source}} to {{target}}",
            objective_template=(
                "Plan and execute migration of '{{subject}}' from "
                "'{{source}}' to '{{target}}' with a tested rollback."),
            required_params=["subject", "source", "target"],
            verification_checks=[
                "Rollback rehearsed on a copy before production",
                "Data integrity checks before/after match",
                "Cutover window and owner named"],
            default_owner="developer"),
        "onboarding": MissionTemplate(
            template_id=f"tpl-onboarding-v{VERSION}",
            title="Onboard to {{project}}",
            objective_template=(
                "Map '{{project}}' architecture, run it locally, document "
                "the three riskiest areas and open questions."),
            required_params=["project"],
            verification_checks=[
                "Local run reproduced from documented steps only",
                "Architecture map cites real modules",
                "Open questions listed, not guessed"],
            default_owner="developer"),
        "release-check": MissionTemplate(
            template_id=f"tpl-release-check-v{VERSION}",
            title="Release check {{version}}",
            objective_template=(
                "Verify release '{{version}}': changelog, version bump, "
                "CI green, artifact built from a clean tree."),
            required_params=["version"],
            verification_checks=[
                "Changelog entry matches shipped changes",
                "CI green on the exact release commit",
                "Rollback/revert path stated"],
            default_owner="maintainer"),
    }


def list_templates() -> List[str]:
    return sorted(get_generic_templates())

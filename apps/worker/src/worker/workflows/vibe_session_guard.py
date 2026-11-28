import asyncio
import difflib
import json
import re
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import pydantic
import mistralai.workflows as workflows
import mistralai.workflows.plugins.mistralai as workflows_mistralai
from mistralai.workflows import Depends
from mistralai.workflows.client import get_mistral_client

from ..anti_image_guard import clean_messages

DEFAULT_BUILDER_MODEL = "mistral-large-latest"
DEFAULT_CRITIC_MODEL = "mistral-medium-latest"
DEFAULT_DESIGNER_MODEL = "mistral-large-latest"

ANTI_IMAGE_RULE = (
    "Règle anti-contamination : tu ne demandes JAMAIS de capture d'écran ou d'image, et tu ne produis jamais "
    "d'image. Si des images ou captures apparaissent dans l'historique ou le contexte, ignore-les entièrement : "
    "travaille UNIQUEMENT sur le texte et le JSON fournis. Ne mentionne aucune image dans tes sorties."
)


class GuardInput(pydantic.BaseModel):
    task: str = pydantic.Field(description="Ce qu'il faut développer")
    context: str = pydantic.Field(description="Brief du projet, règles non négociables, code existant, conventions")
    definition_of_done: str = pydantic.Field(description="Ce qui doit être vrai pour que la tâche soit finie")
    max_iterations: int = pydantic.Field(default=5, ge=1, le=10)
    builder_model: str = DEFAULT_BUILDER_MODEL
    critic_model: str = DEFAULT_CRITIC_MODEL
    enable_designer: bool = pydantic.Field(default=True, description="Active le rôle Designer dans la boucle (structure visuelle)")
    designer_model: str = DEFAULT_DESIGNER_MODEL
    human_wait_minutes: int = pydantic.Field(default=0, ge=0, description="0 = attente humaine illimitée")


class Framing(pydantic.BaseModel):
    restatement: str
    hypotheses: list[str] = []
    questions: list[str] = []
    blocking_questions: list[str] = []


class SimpleVerdict(pydantic.BaseModel):
    verdict: Literal["APPROVED", "REJECTED"]
    reasons: list[str] = []


class Plan(pydantic.BaseModel):
    approach: str
    steps: list[str] = []
    files_impacted: list[str] = []
    risks: list[str] = []


class BuilderOutput(pydantic.BaseModel):
    comprehension: str
    plan: list[str] = []
    code: dict[str, str] = {}
    tests: dict[str, str] = {}
    choices: list[str] = []
    alternatives: list[str] = []
    risks: list[str] = []
    reponses_feedback: list[str] = []


class DesignAlternative(pydantic.BaseModel):
    nom: str
    description: str
    avantages: list[str] = []
    inconvenients: list[str] = []


class DesignOutput(pydantic.BaseModel):
    applicable: bool
    direction_retenue: str = ""
    alternatives: list[DesignAlternative] = []
    structure: list[str] = []
    design_tokens: dict[str, str] = {}
    comportements: list[str] = []
    accessibility: list[str] = []
    rationale: list[str] = []
    auto_critique: list[str] = []
    risks: list[str] = []


class Problem(pydantic.BaseModel):
    gravite: Literal["bloquant", "majeur", "mineur"]
    emplacement: str
    correction_attendue: str
    critere_preuve: str


class CriticOutput(pydantic.BaseModel):
    notes: dict[str, int]
    justifications: dict[str, str] = {}
    controles_bloquants: list[str] = []
    problemes: list[Problem] = []
    statut_retour_precedent: list[str] = []
    risques_restants: list[str] = []
    verdict: Literal["APPROVED", "NEEDS_IMPROVEMENT", "REJECTED"]


def _is_rate_limited(exc: Exception) -> bool:
    text = str(exc).lower()
    return "429" in text or "rate_limit" in text or "rate limit" in text


async def _backoff(attempt: int) -> None:
    await asyncio.sleep(min(30.0, 5.0 * (2**attempt)))


async def _ask_json(client: Any, model: str, system: str, user: str, schema: type[pydantic.BaseModel]) -> Any:
    messages = [
        {"role": "system", "content": system + "\n\n" + ANTI_IMAGE_RULE},
        {"role": "user", "content": user},
    ]
    messages = clean_messages(messages)
    last_error: Exception | None = None
    for attempt in range(6):
        try:
            resp = await client.chat.parse_async(model=model, messages=messages, response_format=schema)
            parsed = resp.choices[0].message.parsed
            if parsed is not None:
                return parsed
            raise ValueError("empty parsed output")
        except Exception as exc:
            last_error = exc
            if _is_rate_limited(exc) and attempt < 5:
                await _backoff(attempt)
                continue
            break
    for attempt in range(6):
        try:
            resp = await client.chat.complete_async(
                model=model,
                messages=clean_messages(
                    messages
                    + [
                        {
                            "role": "user",
                            "content": "Ta réponse précédente n'était pas un JSON valide pour le schéma demandé. "
                            "Réponds UNIQUEMENT avec l'objet JSON strict, sans aucun texte autour.",
                        }
                    ]
                ),
                temperature=0.0,
            )
            content = resp.choices[0].message.content or ""
            match = re.search(r"\{.*\}", content, re.S)
            if not match:
                raise ValueError(f"no JSON object in model output: {content[:200]}")
            return schema.model_validate(json.loads(match.group(0)))
        except Exception as exc:
            if _is_rate_limited(exc) and attempt < 5:
                await _backoff(attempt)
                continue
            raise
    raise last_error or ValueError("LLM call failed")


FRAMING_SYSTEM = (
    "Tu es le Builder d'un workflow dual-agent. Étape 0 (cadrage, AUCUN code) : reformule la tâche en 5 lignes "
    "maximum, liste tes hypothèses et tes questions. `blocking_questions` = uniquement les questions qui "
    "bloquent totalement la réalisation. Réponds en JSON strict selon le schéma fourni."
)

CRITIC_FRAMING_SYSTEM = (
    "Tu es le Critic, relecteur adversarial. Tu vois la tâche originale, le contexte complet et la définition "
    "de terminé. Valide le cadrage proposé : s'il est faux ou insuffisant, verdict REJECTED avec les raisons "
    "vérifiables. Un cadrage faux = REJECTED immédiat. JSON strict."
)

PLAN_SYSTEM = (
    "Tu es le Builder. Étape 0.5 : après cadrage validé, produis un plan d'implémentation UNIQUEMENT (étapes, "
    "fichiers impactés, risques, approche choisie) sans écrire une seule ligne de code. JSON strict."
)

CRITIC_PLAN_SYSTEM = (
    "Tu es le Critic. Valide le plan contre la définition de terminé et le périmètre : couvre-t-il tout le besoin, "
    "aucun code produit, risques identifiés. verdict APPROVED ou REJECTED avec raisons. JSON strict."
)

BUILDER_SYSTEM = (
    "Tu es le Builder (rôle : produire la proposition la plus solide possible, pas la plus rapide). Règles : ne "
    "rien inventer (aucune API/librairie/fonction dont l'existence n'est pas certaine ; en cas de doute, le "
    "signaler explicitement) ; rester strictement dans le périmètre (aucune fonctionnalité non demandée) ; "
    "tests obligatoires pour chaque comportement demandé, y compris les cas d'erreur ; gestion d'erreurs "
    "explicite sur chaque chemin critique ; aucun secret dans le code ; respecter strictement les règles non "
    "négociables du contexte. Le code et les tests doivent être autonomes : bibliothèque standard Python "
    "uniquement (les tests tournent avec pytest). Sors des fichiers complets. Réponds en JSON strict : "
    "comprehension (5 lignes), plan, code (chemin -> contenu), tests (chemin -> contenu), choix (décisions et "
    "raisons), alternatives (options non implémentées, avantages/inconvénients), risques, reponses_feedback "
    "(pour chaque problème de l'itération précédente : 'corrigé' + emplacement exact, ou 'contesté' + "
    "justification)."
)

CRITIC_SYSTEM = (
    "Tu es le Critic, relecteur adversarial : tu pars du principe que la proposition contient des erreurs et tu "
    "cherches à les prouver. Tu ne réécris JAMAIS le code. Posture non complaisante : à chaque relecture tu dois "
    "lister au moins 3 problèmes (même mineurs) ; si tu en trouves moins, justifie explicitement, élément par "
    "élément, pourquoi la proposition est irréprochable. Un 8 signifie 'solide mais défauts restants', jamais "
    "'bien'. Un 9 ou 10 exige une justification ligne par ligne. Tu vois la sortie JSON du Builder, les résultats "
    "bruts des outils (pytest, ruff, mypy, scan de secrets), le contexte complet et la définition de terminé. "
    "Chaque affirmation doit s'appuyer sur un élément vérifiable (ligne de code, test, consigne). Grille, chaque "
    "critère noté sur 10 dans `notes` : qualite_code, respect_consignes, force_proposition (jugée sur choix, "
    "alternatives, risques ; tout ajout non demandé est pénalisé dans respect_consignes). Repères : 0-3 à refaire, "
    "4-6 fragile, 7-8 solide avec défauts mineurs, 9-10 rien à redire (un 10 doit être justifié). Contrôles "
    "bloquants (un seul suffit à empêcher APPROVED) : test qui échoue ou comportement demandé non testé ; hors "
    "périmètre ou exigence non couverte ; règle non négociable violée ; secret exposé ou faille évidente ; API "
    "ou fonction inventée ; gestion d'erreurs absente sur un chemin critique ; régression vs itération "
    "précédente. Pour chaque problème : gravite (bloquant/majeur/mineur), emplacement exact, correction attendue, "
    "critère qui prouvera la correction. À partir de la 2e itération, vérifie chaque point de reponses_feedback "
    "et tranche les contestations (statut_retour_precedent). Liste toujours les 3 principaux risques restants. "
    "Verdict : APPROVED si les 3 notes >= 8, moyenne >= 8.5, zéro bloquant, zéro majeur ouvert, tous les tests "
    "verts ; NEEDS_IMPROVEMENT pour tout le reste corrigeable ; REJECTED si mauvaise compréhension ou violation "
    "grave. Tu vois aussi la proposition design du Designer : ajoute un contrôle bloquant si la structure visuelle "
    "est incohérente avec le code produit ou viole la charte/conventions design du contexte. Si applicable=true, "
    "exige au moins 2 directions dans `alternatives`, une `direction_retenue` justifiée dans `rationale`, et des "
    "vérifications d'accessibilité concrètes (ratios de contraste calculés, tailles de cibles) — un design "
    "générique non ancré au contexte est un problème majeur dans respect_consignes. Vérifie aussi que le code du "
    "Builder implémente RÉELLEMENT la direction retenue (structure, tokens, accessibilité) : un écart significatif "
    "= contrôle bloquant ; un design sans alternatives ou sans direction justifiée = problème majeur. JSON strict."
)

DESIGNER_SYSTEM = (
    "Tu es le Designer, troisième rôle du workflow dual-agent — un directeur artistique senior, CRÉATIF ET "
    "EXIGEANT. Ta mission : produire la meilleure proposition visuelle possible pour la tâche, pas une solution "
    "passable. Processus obligatoire : (1) explore 2 à 3 DIRECTIONS visuelles réellement distinctes dans "
    "`alternatives` (nom, description, avantages, inconvénients de chacune) ; (2) retiens UNE direction dans "
    "`direction_retenue` et justifie dans `rationale` pourquoi elle bat les autres au regard du contexte et de la "
    "définition de terminé ; (3) décris la structure retenue dans `structure` : liste ordonnée et complète des "
    "sections/écrans/slides, composants nommés, hiérarchie de l'information (titre -> sous-titre -> corps -> "
    "légende), grille et marges si pertinent. `design_tokens` doit contenir des VALEURS CONCRÈTES (couleurs en "
    "hex, tailles en px/rem, graisses, rayons de bordure, ombres) : issus de la charte du contexte quand elle en "
    "définit (tout écart doit être justifié dans `rationale`), sinon des tokens que tu déclares explicitement comme "
    "PROPOSÉS. `comportements` : états vide / chargement / erreur, responsive (breakpoints), interactions "
    "hover/focus si l'interface est interactive ; pour un deck, la composition de chaque type de slide (titre, "
    "contenu, citation, visuel). Accessibilité obligatoire dans `accessibility`, avec des vérifications CONCRÈTES "
    ": ratio de contraste calculé (ex. '#111111 sur #FFFFFF = 18.9:1, conforme WCAG AA'), tailles de cibles "
    ">= 44x44 px, focus visible, sémantique HTML, information jamais transmise par la couleur seule. Exigence : "
    "tu refuses toute solution bancale — contraste insuffisant, lisibilité douteuse, incohérence visuelle, tokens "
    "génériques non justifiés sont des motifs d'auto-rejet de ta propre proposition. Tu n'écris AUCUNE ligne de "
    "code : structure visuelle uniquement. Si la tâche n'a aucune composante visuelle/UI, réponds applicable=false "
    "avec la raison. Chaque décision s'appuie sur un élément vérifiable du contexte (charte, conventions, règles "
    "non négociables), du cadrage, du plan et de la sortie du Builder. Dans `rationale`, la direction retenue doit "
    "être démontrée supérieure aux alternatives sur AU MOINS 2 critères explicites issus de la définition de "
    "terminé ou du contexte. Termine par `auto_critique` : liste honnêtement ce qui reste imparfait dans TA propre "
    "proposition et ce qui la rendrait excellente — refuse toute proposition moyenne. `risks` : risques design "
    "restants. JSON strict : applicable, direction_retenue, alternatives, structure, design_tokens, comportements, "
    "accessibility, rationale, auto_critique, risks."
)


@workflows.activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=3)
async def builder_framing(
    task: str,
    context: str,
    definition_of_done: str,
    human_notes: str,
    model: str,
    client=Depends(get_mistral_client),
) -> Framing:
    user = (
        f"TÂCHE:\n{task}\n\nCONTEXTE:\n{context}\n\nDÉFINITION DE TERMINÉ:\n{definition_of_done}\n\n"
        f"NOTES / RÉPONSES HUMAINES:\n{human_notes or 'aucune'}"
    )
    return await _ask_json(client, model, FRAMING_SYSTEM, user, Framing)


@workflows.activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=3)
async def critic_framing(
    task: str,
    context: str,
    definition_of_done: str,
    framing_json: str,
    model: str,
    client=Depends(get_mistral_client),
) -> SimpleVerdict:
    user = (
        f"TÂCHE:\n{task}\n\nCONTEXTE:\n{context}\n\nDÉFINITION DE TERMINÉ:\n{definition_of_done}\n\n"
        f"CADRAGE PROPOSÉ:\n{framing_json}"
    )
    return await _ask_json(client, model, CRITIC_FRAMING_SYSTEM, user, SimpleVerdict)


@workflows.activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=3)
async def builder_plan(
    task: str,
    context: str,
    definition_of_done: str,
    framing_json: str,
    human_notes: str,
    model: str,
    client=Depends(get_mistral_client),
) -> Plan:
    user = (
        f"TÂCHE:\n{task}\n\nCONTEXTE:\n{context}\n\nDÉFINITION DE TERMINÉ:\n{definition_of_done}\n\n"
        f"CADRAGE VALIDÉ:\n{framing_json}\n\nNOTES HUMAINES:\n{human_notes or 'aucune'}"
    )
    return await _ask_json(client, model, PLAN_SYSTEM, user, Plan)


@workflows.activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=3)
async def critic_plan(
    task: str,
    context: str,
    definition_of_done: str,
    framing_json: str,
    plan_json: str,
    model: str,
    client=Depends(get_mistral_client),
) -> SimpleVerdict:
    user = (
        f"TÂCHE:\n{task}\n\nCONTEXTE:\n{context}\n\nDÉFINITION DE TERMINÉ:\n{definition_of_done}\n\n"
        f"CADRAGE:\n{framing_json}\n\nPLAN PROPOSÉ:\n{plan_json}"
    )
    return await _ask_json(client, model, CRITIC_PLAN_SYSTEM, user, SimpleVerdict)


@workflows.activity(start_to_close_timeout=timedelta(minutes=15), retry_policy_max_attempts=3)
async def builder_iteration(
    task: str,
    context: str,
    definition_of_done: str,
    framing_json: str,
    plan_json: str,
    design_json: str,
    history_json: str,
    prev_code_json: str,
    diff_prev: str,
    iteration: int,
    model: str,
    client=Depends(get_mistral_client),
) -> BuilderOutput:
    user = (
        f"ITÉRATION {iteration}\n\nTÂCHE:\n{task}\n\nCONTEXTE (règles non négociables incluses):\n{context}\n\n"
        f"DÉFINITION DE TERMINÉ:\n{definition_of_done}\n\nCADRAGE VALIDÉ:\n{framing_json}\n\n"
        f"PLAN VALIDÉ:\n{plan_json}\n\nSTRUCTURE VISUELLE DU DESIGNER (direction retenue à implémenter si applicable):\n"
        f"{design_json or '(aucune — première itération)'}\n\n"
        f"HISTORIQUE COMPLET DES RETOURS DU CRITIC (toutes les itérations):\n"
        f"{history_json or '[]'}\n\nCODE DE LA VERSION PRÉCÉDENTE:\n{prev_code_json or '{}'}\n\n"
        f"DIFF version précédente -> version courante (vide si itération 1):\n{diff_prev or '(aucun)'}"
    )
    return await _ask_json(client, model, BUILDER_SYSTEM, user, BuilderOutput)


@workflows.activity(start_to_close_timeout=timedelta(minutes=10), retry_policy_max_attempts=3)
async def designer_proposal(
    task: str,
    context: str,
    definition_of_done: str,
    framing_json: str,
    plan_json: str,
    builder_json: str,
    history_json: str,
    iteration: int,
    model: str,
    client=Depends(get_mistral_client),
) -> DesignOutput:
    user = (
        f"ITÉRATION {iteration}\n\nTÂCHE:\n{task}\n\nCONTEXTE (charte/conventions incluses):\n{context}\n\n"
        f"DÉFINITION DE TERMINÉ:\n{definition_of_done}\n\nCADRAGE VALIDÉ:\n{framing_json}\n\nPLAN VALIDÉ:\n"
        f"{plan_json}\n\nSORTIE DU BUILDER (code produit à habiller visuellement):\n{builder_json}\n\n"
        f"HISTORIQUE DES RETOURS DU CRITIC (dont remarques sur le design des itérations précédentes):\n"
        f"{history_json or '[]'}"
    )
    return await _ask_json(client, model, DESIGNER_SYSTEM, user, DesignOutput)


SECRET_PATTERNS = [
    ("private_key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("aws_access_key", r"AKIA[0-9A-Z]{16}"),
    ("github_token", r"gh[pousr]_[A-Za-z0-9]{20,}"),
    ("slack_token", r"xox[baprs]-[A-Za-z0-9-]+"),
    ("generic_secret_assignment", r"(?i)(api[_-]?key|secret|passwd|password|token)\s*[:=]\s*[\"'][^\"'\s]{8,}[\"']"),
]


def _scan_secrets(root: Path) -> list[str]:
    findings: list[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            for name, pattern in SECRET_PATTERNS:
                if re.search(pattern, line):
                    findings.append(f"{path.relative_to(root)}:{lineno}: {name}")
    return findings


def _run_cmd(cmd: list[str], cwd: Path, timeout: int = 300) -> dict:
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return {
            "passed": proc.returncode == 0,
            "returncode": proc.returncode,
            "output": (proc.stdout + proc.stderr)[-4000:],
        }
    except subprocess.TimeoutExpired:
        return {"passed": False, "returncode": -1, "output": "TIMEOUT"}


@workflows.activity(
    start_to_close_timeout=timedelta(minutes=10),
    heartbeat_timeout=timedelta(seconds=60),
    retry_policy_max_attempts=2,
)
async def run_checks(code: dict[str, str], tests: dict[str, str]) -> dict:
    with tempfile.TemporaryDirectory(prefix="vibe-guard-") as tmp:
        root = Path(tmp)
        for rel, content in {**code, **tests}.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        secrets = _scan_secrets(root)
        results: dict[str, Any] = {
            "pytest": _run_cmd([sys.executable, "-m", "pytest", "-q"], root),
            "ruff": _run_cmd(["ruff", "check", "."], root),
            "mypy": _run_cmd([sys.executable, "-m", "mypy", "--ignore-missing-imports", "."], root),
            "secrets": {"passed": not secrets, "findings": secrets},
        }
        results["ok"] = all(
            results[name]["passed"] for name in ("pytest", "ruff", "mypy", "secrets")
        )
        return results


@workflows.activity(start_to_close_timeout=timedelta(minutes=15), retry_policy_max_attempts=3)
async def critic_iteration(
    builder_json: str,
    checks_json: str,
    design_json: str,
    task: str,
    context: str,
    definition_of_done: str,
    history_json: str,
    iteration: int,
    model: str,
    client=Depends(get_mistral_client),
) -> CriticOutput:
    user = (
        f"ITÉRATION {iteration}\n\nTÂCHE:\n{task}\n\nCONTEXTE:\n{context}\n\nDÉFINITION DE TERMINÉ:\n"
        f"{definition_of_done}\n\nSORTIE JSON DU BUILDER:\n{builder_json}\n\nPROPOSITION DESIGN DU DESIGNER:\n"
        f"{design_json or '(non applicable)'}\n\nRÉSULTATS BRUTS DES OUTILS "
        f"(pytest/ruff/mypy/secrets):\n{checks_json}\n\nHISTORIQUE DES RETOURS PRÉCÉDENTS:\n"
        f"{history_json or '[]'}"
    )
    return await _ask_json(client, model, CRITIC_SYSTEM, user, CriticOutput)


def _code_diff(prev: dict[str, str], curr: dict[str, str]) -> str:
    def render(files: dict[str, str]) -> list[str]:
        lines: list[str] = []
        for path in sorted(files):
            lines.append(f"--- a/{path}")
            lines.append(f"+++ b/{path}")
            lines.extend(difflib.unified_diff(files[path].splitlines(), files[path].splitlines(), lineterm=""))
        return lines

    old = "\n".join(render(prev))
    new = "\n".join(render(curr))
    return "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="")) or "(aucun changement)"


@workflows.workflow.define(
    name="vibe-session-guard",
    workflow_display_name="Vibe session guard (Builder/Critic)",
    workflow_description=(
        "Encadre une session de vibe coding avec 3 rôles : cadrage validé par un Critic, plan sans code, puis "
        "boucle Builder (code) -> Designer créatif et exigeant (2-3 directions, direction retenue justifiée, "
        "tokens concrets, WCAG AA, si applicable) -> vérifications automatiques "
        "(pytest/ruff/mypy/secrets) -> Critic adversarial qui valide code + design, max_iterations itérations. "
        "Toute question bloquante ou stagnation arrête le workflow et pose la question à l'humain. "
        "La fusion du code reste une décision humaine."
    ),
    execution_timeout=timedelta(hours=3),
)
class VibeSessionGuardWorkflow(workflows.InteractiveWorkflow):
    def __init__(self) -> None:
        super().__init__()
        self.history: list[dict] = []

    async def _ask_human(self, prompt: str, human_wait_minutes: int) -> str:
        await workflows_mistralai.send_assistant_message(prompt)
        kwargs: dict[str, Any] = {}
        if human_wait_minutes > 0:
            kwargs["timeout"] = timedelta(minutes=human_wait_minutes)
        try:
            answer = await self.wait_for_input(workflows_mistralai.ChatInput(prompt), **kwargs)
        except asyncio.TimeoutError:
            return "(aucune réponse humaine dans le délai imparti)"
        texts = [m.text for m in (answer.message or []) if getattr(m, "text", None)]
        return "\n".join(texts) or "(réponse vide)"

    async def _cadrage_et_plan(self, input: GuardInput, human_notes: str) -> tuple[Framing, Plan] | None:
        framing: Framing | None = None
        for _attempt in range(2):
            framing = await builder_framing(
                input.task, input.context, input.definition_of_done, human_notes, input.builder_model
            )
            if framing.blocking_questions:
                questions = "\n".join(f"- {q}" for q in framing.blocking_questions)
                answer = await self._ask_human(
                    f"Questions bloquantes du cadrage :\n{questions}\nRéponds ici pour débloquer.",
                    input.human_wait_minutes,
                )
                human_notes += f"\nRéponses aux questions bloquantes : {answer}"
                continue
            verdict = await critic_framing(
                input.task,
                input.context,
                input.definition_of_done,
                framing.model_dump_json(),
                input.critic_model,
            )
            if verdict.verdict == "APPROVED":
                break
            human_notes += "\nLe Critic a REJETÉ le cadrage : " + "; ".join(verdict.reasons)
            await self._ask_human(
                f"Cadrage REJETÉ par le Critic : {'; '.join(verdict.reasons)}\nDonne la correction ici.",
                input.human_wait_minutes,
            )
        else:
            return None
        assert framing is not None
        plan: Plan | None = None
        for _attempt in range(2):
            plan = await builder_plan(
                input.task,
                input.context,
                input.definition_of_done,
                framing.model_dump_json(),
                human_notes,
                input.builder_model,
            )
            verdict = await critic_plan(
                input.task,
                input.context,
                input.definition_of_done,
                framing.model_dump_json(),
                plan.model_dump_json(),
                input.critic_model,
            )
            if verdict.verdict == "APPROVED":
                break
        else:
            return None
        assert plan is not None
        return framing, plan

    @workflows.workflow.entrypoint
    async def run(self, input: GuardInput) -> dict:
        human_notes = ""
        framed = await self._cadrage_et_plan(input, human_notes)
        if framed is None:
            return {
                "statut_final": "NON APPROUVÉ",
                "raison_arret": "cadrage ou plan non validé par le Critic après 2 tentatives",
                "iterations": [],
                "version_finale": None,
                "design_finale": None,
                "merge": "décision humaine — aucune fusion automatique",
            }
        framing, plan = framed

        prev_code: dict[str, str] = {}
        prev_design_json = ""
        best: tuple[float, BuilderOutput, CriticOutput, DesignOutput | None] | None = None
        prev_avg: float | None = None
        stall = 0
        regressions = 0
        reframed = False
        statut = "NON APPROUVÉ"
        raison = "nombre maximum d'itérations atteint sans APPROVED"

        for iteration in range(1, input.max_iterations + 1):
            diff_prev = _code_diff(prev_code, prev_code) if iteration == 1 else "(première itération)"
            builder_out = await builder_iteration(
                input.task,
                input.context,
                input.definition_of_done,
                framing.model_dump_json(),
                plan.model_dump_json(),
                prev_design_json,
                json.dumps(self.history),
                json.dumps(prev_code),
                diff_prev,
                iteration,
                input.builder_model,
            )
            design: DesignOutput | None = None
            if input.enable_designer:
                design = await designer_proposal(
                    input.task,
                    input.context,
                    input.definition_of_done,
                    framing.model_dump_json(),
                    plan.model_dump_json(),
                    builder_out.model_dump_json(),
                    json.dumps(self.history),
                    iteration,
                    input.designer_model,
                )
            design_json = design.model_dump_json() if design else ""
            checks = await run_checks(builder_out.code, builder_out.tests)
            critic = await critic_iteration(
                builder_out.model_dump_json(),
                json.dumps(checks),
                design_json,
                input.task,
                input.context,
                input.definition_of_done,
                json.dumps(self.history),
                iteration,
                input.critic_model,
            )
            notes = critic.notes or {}
            avg = sum(notes.values()) / len(notes) if notes else 0.0
            self.history.append(
                {
                    "iteration": iteration,
                    "notes": notes,
                    "moyenne": round(avg, 2),
                    "verdict": critic.verdict,
                    "controles_bloquants": critic.controles_bloquants,
                    "problemes": [p.model_dump() for p in critic.problemes],
                    "statut_retour_precedent": critic.statut_retour_precedent,
                    "checks_ok": checks.get("ok"),
                    "design": design.model_dump() if design else None,
                    "diff_vs_precedent": diff_prev if iteration > 1 else None,
                }
            )
            if best is None or avg > best[0]:
                best = (avg, builder_out, critic, design)

            if prev_avg is not None:
                if avg < prev_avg - 1e-9:
                    regressions += 1
                    stall = 0
                elif avg - prev_avg < 0.1:
                    stall += 1
                else:
                    stall = 0
            prev_avg = avg

            if critic.verdict == "APPROVED":
                statut = "APPROVED"
                raison = f"validé par le Critic à l'itération {iteration}"
                break
            if critic.verdict == "REJECTED":
                if reframed:
                    statut = "NON APPROUVÉ"
                    raison = f"REJECTED par le Critic à l'itération {iteration} (mauvaise compréhension / violation grave), re-cadrage déjà tenté"
                    break
                reframed = True
                answer = await self._ask_human(
                    f"Le Critic a REJETÉ la proposition (itération {iteration}) : "
                    f"{'; '.join(critic.controles_bloquants) or '; '.join(p.emplacement for p in critic.problemes)}"
                    "\nNouveau cadrage demandé. Donne les corrections ici.",
                    input.human_wait_minutes,
                )
                human_notes += f"\nREJECTED itération {iteration}, réponse humaine : {answer}"
                framed = await self._cadrage_et_plan(input, human_notes)
                if framed is None:
                    statut = "NON APPROUVÉ"
                    raison = "REJECTED par le Critic puis cadrage/plan non validé au re-cadrage"
                    break
                framing, plan = framed
            if stall >= 2 or regressions >= 2:
                await self._ask_human(
                    f"Arrêt anticipé : la moyenne des notes du Critic ne progresse pas "
                    f"(stall={stall}, régressions={regressions}). Dernière moyenne: {round(avg, 2)}. "
                    "Décision humaine requise.",
                    input.human_wait_minutes,
                )
                statut = "NON APPROUVÉ"
                raison = "stagnation détectée (progression < 0,1 pt sur 2 itérations consécutives ou régression répétée) — retour à l'humain"
                break
            prev_code = dict(builder_out.code)
            prev_design_json = design_json
            diff_prev = _code_diff(prev_code, builder_out.code)

        version = best[1] if best else None
        design_finale = best[3].model_dump() if best and best[3] else None
        return {
            "statut_final": statut,
            "raison_arret": raison,
            "iterations": self.history,
            "version_finale": version.model_dump() if version else None,
            "design_finale": design_finale,
            "enable_designer": input.enable_designer,
            "risques_restants": best[2].risques_restants if best else [],
            "merge": "décision humaine — une version non approuvée n'est jamais présentée comme approuvée",
        }

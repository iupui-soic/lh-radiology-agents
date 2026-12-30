"""Tool registry — maps study type to AI tools. v1 returns names only (stubs)."""
from __future__ import annotations
import re

_REGISTRY: dict[str, dict[str, list[str]]] = {
    "CT": {
        "chest":   ["lung-nodule-detect", "pe-detect"],
        "head":    ["ich-detect", "stroke-detect"],
        "abdomen": ["liver-lesion-detect"],
        "pelvis":  ["pelvic-fracture-detect"],
        "spine":   ["vertebral-fracture-detect"],
        "aorta":   ["aortic-dissection-detect"],
        "*":       ["generic-ct-screen"],
    },
    "MR": {
        "brain":   ["brain-tumor-screen", "ms-lesion-detect"],
        "spine":   ["cord-compression-detect"],
        "breast":  ["breast-mri-screen"],
        "knee":    ["knee-mri-screen"],
        "shoulder": ["shoulder-mri-screen"],
        "*":       ["generic-mr-screen"],
    },
    "CR": {
        "chest":   ["cxr-screen", "pneumothorax-detect", "effusion-detect",
                    "consolidation-detect", "edema-detect"],
        "*":       ["generic-xr-screen"],
    },
    "DX": {
        "chest":   ["cxr-screen", "pneumothorax-detect", "effusion-detect",
                    "consolidation-detect", "edema-detect"],
        "*":       ["generic-xr-screen"],
    },
    "MG": {
        "*":       ["mammo-screen"],
    },
    "US": {
        "abdomen": ["gallstone-detect"],
        "thyroid": ["thyroid-nodule-detect"],
        "pelvis":  ["pelvic-us-screen"],
        "*":       ["generic-us-screen"],
    },
    "PT": {
        "whole body": ["fdg-uptake-screen"],
        "brain":      ["brain-pet-screen"],
        "*":          ["generic-pet-screen"],
    },
    "NM": {
        "bone":       ["bone-scan-screen"],
        "myocardial": ["myocardial-perfusion-screen"],
        "*":          ["generic-nm-screen"],
    },
    "XA": {
        "coronary": ["coronary-stenosis-detect"],
        "cerebral": ["cerebral-aneurysm-detect"],
        "*":        ["generic-xa-screen"],
    },
}

# How radiologists actually name the region a key stands for (#63).
#
# The registry keys are anatomical ("chest", "head"), but a DICOM StudyDescription carries the
# PROTOCOL name the department typed -- "CTPA", "CXR", "CT BRAIN". Matching the key alone means a
# study whose description never spells out the anatomy falls through to the modality's generic
# screen: `CT BRAIN` and `NCCT BRAIN` missed `ich-detect`, `MRI HEAD` missed the brain tools, `CXR`
# missed `pneumothorax-detect`, and `CTPA` missed the very tool named after it. Half the real
# descriptions we can name selected the wrong tool set.
#
# Keyed by REGION, not by modality, on purpose: CT calls it "head" and MR calls it "brain", so each
# is the other's alias and a `CT BRAIN` / `MRI HEAD` both land correctly.
#
# Only regions that need department-specific synonyms are listed. Registry keys without aliases
# still match their literal name in a study description.
_REGION_ALIASES: dict[str, tuple[str, ...]] = {
    "chest":   ("cxr", "ctpa", "thorax", "lung", "lungs", "pulmonary", "chst", "ild"),
    "head":    ("brain", "cerebral", "cranial", "circle of willis", "cow"),
    "brain":   ("head", "cerebral", "cranial", "dementia"),
    "abdomen": ("abd", "ruq", "luq", "liver", "hepatic", "gallbladder", "biliary", "gb",
                "hepatobiliary", "hcc"),
    "pelvis":  ("pelv",),
    # "vertebral" and "cervical" are deliberately NOT spine aliases. A `CT ANGIO VERTEBRAL ARTERIES`
    # is a neck-vessel study and a `CT CERVICAL CANCER` is a uterine-cervix study; neither is a
    # spine study, and both matched the spine tools when those words were aliases. They also buy
    # nothing: a real spine study says so (`CT LUMBAR SPINE`, `MRI C-SPINE`), which the `spine` key
    # already catches.
    "spine":   ("lumbar", "cauda"),
    "aorta":   ("aortic", "aaa", "evar", "tevar"),
    "thyroid": ("thyr",),
    "knee":    ("acl",),
    "shoulder": ("rotator cuff",),
    "bone":    ("mdp", "skeletal"),
    "myocardial": ("lexiscan",),
}

# Words that mean a region on one modality only, or only when nothing else in the name says otherwise
# (#240). A CT of the kidneys covers the abdomen, but an ultrasound of them does not look at the
# gallbladder. Sestamibi is a heart scan with "stress rest" and a parathyroid scan without.
#
# (modality, region) -> rows of (words, unless). A row counts when one of its words is in the name and
# none of its `unless` words is. `unless` drops that row only: `CTA NECK AND AORTA DISSECTION` still
# names the aorta. Both match on word boundaries, like the aliases.
_REGION_WORDS: dict[tuple[str, str], tuple[tuple[str, str | None], ...]] = {
    ("CT", "chest"): (
        (r"c/a/p|(?<!knee[\s-])cap", None),                  # the knee cap is the patella
        (r"pe", r"tubes?"),                                  # ear tubes
        (r"hrct", r"bones?|petrous|temporal|mastoids?|iacs?|ears?|cochlea\w*|sinus(?:es)?|pns|orbit\w*"),
        (r"ldct\s+screen\w*", None),                         # a low-dose CT of the kidneys is LDCT too
    ),
    ("CT", "abdomen"): (
        (r"(?<!knee[\s-])cap|kub|ivp|urogra\w+|enterogra\w+|pancrea\w+", None),
        (r"a/p", r"scanogram"),                              # the front-to-back view of the legs
        # A head or neck CT by "renal protocol" spares the kidneys and does not scan them. Only words about
        # contrast may stand between: CHEST RENAL PROTOCOL can be the staging of a kidney tumor.
        (r"renal", r"renal\s+(?:insufficiency|failure|dose|function)|"
                   r"(?:head|brain|neck)\W+(?:(?:wo?|w/o|with(?:out)?|contrast)\W+)*renal\s+protocol"),
        (r"adrenals?|kidneys?", None),
    ),
    ("CT", "pelvis"): (
        (r"(?<!knee[\s-])cap", None),
        (r"a/p", r"scanogram"),
    ),
    ("CT", "head"): (
        (r"(?:nc)?cta?\s+hd", None),                         # elsewhere in a name, HD is high definition
        (r"stroke", r"stroke\s+volume"),
    ),
    ("CT", "aorta"): (
        # not another artery, and not an operation on the lymph nodes, which the armpit and the groin
        # name without the word "node"
        (r"dissection", r"arter(?:y|ies)|sma|coronary|carotids?|vertebrals?|neck|nodes?|"
                        r"(?:axilla(?:ry)?|inguinal|groin|lns?)\s+dissection"),
    ),
    ("MR", "brain"): (
        (r"stroke", r"stroke\s+volume"),
        # multiple sclerosis, unless the scan is of the cord
        (r"ms\s+(?:f/u|follow[\s-]?up|protocol)", r"spin\w+|cord"),
    ),
    ("US", "pelvis"): (
        (r"tvus|uterus|ovar(?:y|ies|ian)", r"ob(?:stetric\w*)?|pregnan\w+|gravid|trimester"),
        (r"adnexal?", r"ocular|orbit\w*"),                   # the eye has adnexa too
    ),
    ("PT", "whole body"): (
        # the scan range, not a scan of the thighs or the legs
        (r"(?:skull|base|eyes?|vertex|head)\s+to\s+(?:mid[\s-]*)?(?:thighs?|toes?)", None),
        (r"restaging", r"brain"),
    ),
    ("PT", "brain"): ((r"amyloid", r"cardiac|heart"),),
    ("NM", "myocardial"): ((r"stress\W+(?:and\s+)?rest|rest\W+(?:and\s+)?stress", None),),
    ("XA", "coronary"): ((r"cor\s+angio\w*|pci", None),),
    ("XA", "cerebral"): (
        (r"neuro[\s-]*angio\w*", r"spin\w+"),
        (r"ica\s+aneurysms?", None),                         # ICA alone is also invasive coronary angiography
    ),
}

# A region can be NAMED in a description and still not be the study's subject.
#
# "Head" is the case that bites: a `CT FEMORAL HEAD`, `MRI HEAD OF FEMUR` or `MR HUMERAL HEAD` is a
# joint, not a brain. The `head` key is matched as a plain substring, so `CT FEMORAL HEAD` selects
# `ich-detect` on main TODAY -- this predates the alias table, which merely extends the same flaw to
# MR through the head<->brain cross-alias.
#
# Requiring a leading modality token (`CT HEAD`, `MRI HEAD`) does not fix it: `MRI HEAD OF FEMUR` is
# a real way to name the study and still matches "MRI HEAD". What separates the two is the BONE --
# but the bone must sit NEXT TO "head" (`<bone> head` / `head of <bone>`), NOT anywhere in the
# description. Refusing the region on any bone word anywhere is too blunt: a polytrauma
# `CT HEAD ABDOMEN PELVIS FEMUR` is a real brain scan, and dropping `ich-detect` because "femur"
# appears elsewhere silently removes intracranial-hemorrhage screening from exactly the studies
# that need it. Matching the adjacency also lets the bone list be complete without that risk, so
# `fibular head`, `mandibular head` (TMJ) etc. are covered too, not just femoral/humeral. `heads?`
# keeps the plural consistent (`MR FEMORAL HEADS`).
_MSK_BONE = (
    "femoral|femur|humeral|humerus|radial|radius|ulnar|ulna|fibular|fibula|tibial|tibia|"
    "mandibular|mandible|condylar|condyle|patellar|patella|metacarpal|metatarsal|hip|shoulder"
)
_MSK_JOINT_HEAD = re.compile(
    rf"\b(?:{_MSK_BONE})\s+heads?\b|\bheads?\s+of\s+(?:the\s+)?(?:{_MSK_BONE})\b"
)

# A TAVR-planning CT names the aorta without being a dissection study (#64, PI ruling
# 2026-07-15): it is an elective aortic-stenosis valve/annulus sizing study, imaging the aorta
# only for access planning, and that population is not the acute-dissection population -- running
# a dissection detector on it is off-indication. `CT CARDIAC AORTIC ROOT` stays matched by the
# same ruling: a type-A dissection genuinely involves the root.
#
# The exclusion is the adjacency bigram "tavr planning", NOT the bare device acronym -- same
# lesson as the bone-head exclusion above: refusing the region on a word ANYWHERE is too blunt.
# A post-TAVR surveillance CT of the aorta is aorta imaging in a population that CAN dissect,
# and excluding on "tavr" alone would silently remove its dissection screen. A wrong exclusion
# deletes screening; over-narrow beats over-broad here.
# The PI REVERSED the aortic-root half of the 2026-07-15 ruling on #64 (2026-08-06): "TAVR
# planning and aortic-root CTs are valve and annulus sizing studies, ordered on a known workup,
# not on suspicion of dissection. A screening detector firing there adds noise where a specialist
# is already looking at the root." The earlier ruling kept the root matched because a type-A
# dissection involves it; the reversal's point is that a dedicated root study is not ordered on
# that question. The comment above still records the original reasoning, because knowing the call
# was revisited matters more than a tidy file -- but the TAVR-only pattern it described is gone,
# folded into the alternation below rather than left defined and referenced by nothing.
#
# The reversal's stated safety net does not exist, so do not rely on it. It was justified with
# "if a dissection question is real the order carries it, and the reasonCode path selects the tool
# anyway" -- that is not what the reasonCode path does. `aortic-dissection-detect` is not a key in
# handler._REASON_CODE_RULES (only pneumothorax/pe/effusion are), and that path is a per-tool
# ENRICHMENT loop over the tools this function already returned (handler.py `for tool in tools:`),
# so it cannot add back a tool an exclusion removed. Verified by running it: an excluded
# description carrying reasonCode I71.00 selects ['generic-ct-screen'] and nothing else. The same
# is true of the TAVR exclusion that shipped before this one.
#
# So this exclusion SUBTRACTS a screen outright, with no fallback underneath it. The clinical call
# is the PI's and stands; the point here is that the rescues below are the only thing keeping a
# real dissection study screened, which is why they are not optional.
#
# THE RESCUES WERE ENUMERATED FROM A CORPUS, NOT BY INSPECTION. Three review rounds each found a
# real hole by reading the pattern (TAVR planning, then post-operative roots, then acute aortic
# syndrome and scan-range descriptions) and each round was still incomplete, so the last round was
# done by writing down every way a department names a root study and running them. The corpus is
# the test table below plus the corpus item on #64; extend BOTH when a new naming turns up.
#
# Each rescue is the over-narrow-beats-over-broad rule made literal, because a wrong exclusion
# DELETES a screen while a wrong inclusion only adds noise:
#
#   1. "dissection" anywhere -- a study that says it is a dissection study is one whatever else it
#      names, so "CT AORTIC ROOT DISSECTION PROTOCOL" keeps its screen.
#   2. _AORTA_OPERATED -- a root that has been replaced, repaired, grafted or stented is
#      surveillance in a population that can dissect, and at higher risk than an unoperated one
#      (anastomotic pseudoaneurysm, new dissection at the suture line). This is the SAME reason
#      `CT AORTA POST TAVR` keeps its screen, pinned in
#      test_the_exclusions_do_not_cost_the_real_studies -- "the exclusion refuses a region; it must
#      not refuse the studies the region exists for". Without this, `CT POST AORTIC ROOT REPAIR`
#      lost its screen while `CT AORTA POST TAVR` kept one, which is the same clinical situation
#      described two ways.
#   3. _AORTA_ACUTE -- the rest of acute aortic syndrome. Intramural haematoma and penetrating
#      ulcer are the other two thirds of the triad with dissection and are there BECAUSE they are
#      hard to tell apart; rupture, transection and traumatic injury are a root that may be
#      dissecting now; aneurysm/dilatation/ectasia are the substrate it arises in; abscess,
#      endocarditis, aortitis and mycotic aneurysm destroy the wall the same way. "Ordered on a
#      known workup, not on suspicion of dissection" -- the reversal's own test -- does not
#      describe any of them.
#   4. _AORTA_BEYOND_THE_ROOT -- the root is the SCAN RANGE and the aorta is the subject. Same trap
#      as `head`, which is why _MSK_JOINT_HEAD matches an adjacency: "aortic root" appearing
#      ANYWHERE is not evidence the study is about the root. `CTA THORACIC AORTA AORTIC ROOT` and
#      `CTA AORTA AORTIC ROOT TO BIFURCATION` name a CTA's coverage, and the aorta they cover is
#      exactly what the dissection screen is for. Named segments match as an adjacency
#      (`thoracic aorta`, not a bare "thoracic" -- see the alias note above on `CT THORACIC SPINE`),
#      so `CT ROOT OF AORTA` and `CT ROOT OF THE AORTA` still exclude.
#
# Rescues 1-3 apply to EVERY branch; rescue 4 applies only to the root branch, and that asymmetry
# is load-bearing rather than tidiness. A real TAVR-planning CT covers the iliofemoral access run
# and often the arch, so `CT AORTIC VALVE TAVR PLANNING WITH ILIOFEMORAL RUNOFF` names territory
# beyond the root while being the exact study !82 already ruled out. Applying rescue 4 to it would
# undo a shipped ruling on one of the commonest real protocol names. A study that DECLARES itself
# planning is a sizing study whatever territory it covers; a study that merely names the root is a
# sizing study only if it does not also name territory beyond the root. Pinned both ways below.
#
# The cues are deliberately specific ("post-op", not a bare "post") so a sizing study written as
# `AORTIC ROOT POST CONTRAST` is not rescued by the word "post". Where they do over-rescue, that
# is the safe direction: keeping a screen costs noise, losing one costs a finding.
_AORTA_OPERATED = (
    r"post[\s-]?op(?:erative)?|status\s+post|s/p|replacement|repair|\w*graft|stent|conduit"
    r"|bentall|endoleak|prosthe(?:sis|tic)|redo|surveillance|follow[\s-]?up"
)
_AORTA_ACUTE = (
    r"\w*aneurysm(?:al|s)?|rupture[ds]?|intramural|h(?:a)?ematoma|ulcer\w*|transection|trauma\w*"
    r"|acute|emergen(?:t|cy)|abscess|endocarditis|aortitis|mycotic|dilat\w*|ectasia|ectatic"
    # the same entities under the abbreviations a terse department types. These only ever ADD a
    # screen, and none of them can plausibly appear in a valve-sizing description.
    r"|aad|aas|imh|pau"
)
_AORTA_BEYOND_THE_ROOT = (
    r"(?:thoracic|thoraco[\s-]?abdominal|abdominal|ascending|descending|entire|whole|total)"
    r"\s+aorta|aorto[\s-]?(?:iliac|femoral)|ilio[\s-]?femoral|arch|bifurcation|iliacs?"
    r"|runoff|run[\s-]?off"
)
_AORTA_SIZING_STUDY = re.compile(
    rf"^(?!.*\bdissection\b)"
    rf"(?!.*\b(?:{_AORTA_OPERATED})\b)"
    rf"(?!.*\b(?:{_AORTA_ACUTE})\b)"
    rf"(?:.*\btavr[\s-]+planning\b"
    rf"|(?!.*\b(?:{_AORTA_BEYOND_THE_ROOT})\b)"
    rf".*(?:\baortic\s+root\b|\broot\s+of\s+(?:the\s+)?aorta\b))"
)

_REGION_EXCLUSIONS: dict[str, re.Pattern[str]] = {
    "head":  _MSK_JOINT_HEAD,
    "brain": _MSK_JOINT_HEAD,
    "aorta": _AORTA_SIZING_STUDY,
}

# Aliases match on WORD BOUNDARIES, unlike the plain-substring match on the key itself.
#
# They have to. An alias is short and clinical where a key is anatomical, so it turns up inside
# unrelated words: "liver" sits inside "deLIVERy", which means a plain substring match hands an
# obstetric `US OB DELIVERY PLANNING` the abdomen region and runs `gallstone-detect` on it. Widening
# the match must not also loosen it -- guarded in tests/test_handler.py.
#
# Related: "thoracic" is deliberately NOT an alias of chest, because a `CT THORACIC SPINE` is a spine
# study. ("thorax" is safe -- it is not a substring of "thoracic".)
#
# The boundary costs nothing on real descriptions: `CT L-SPINE` and `MRI C-SPINE` still match,
# because a hyphen is a word boundary too.
_ALIAS_RE: dict[str, re.Pattern[str]] = {
    region: re.compile(r"\b(?:" + "|".join(re.escape(a) for a in aliases) + r")\b")
    for region, aliases in _REGION_ALIASES.items()
}


def _whole_words(words: str) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{words})\b")


_WORDS_RE = {
    place: [(_whole_words(words), unless and _whole_words(unless)) for words, unless in rows]
    for place, rows in _REGION_WORDS.items()
}


def _matches_region(desc: str, key: str, modality: str) -> bool:
    """Does this study description name the given body region — under any of its names?

    Additive over the old `key in desc` test in every case EXCEPT an excluded one: a description
    that matched a region before still matches it unless the exclusion says the region is not what
    the study is about. That single subtraction is deliberate and is the point of `_REGION_EXCLUSIONS`
    -- `CT FEMORAL HEAD` selects `ich-detect` today and should not.
    """
    excluded = _REGION_EXCLUSIONS.get(key)
    if excluded and excluded.search(desc):
        return False
    if key in desc:
        return True
    pattern = _ALIAS_RE.get(key)
    if pattern and pattern.search(desc):
        return True
    return any(words.search(desc) and not (unless and unless.search(desc))
               for words, unless in _WORDS_RE.get((modality, key), ()))


# Modality values that carry no diagnostic image to screen: a secondary capture (our own AI evidence capture
# is one), a structured report, a presentation state, a key-object selection (#186).
_NON_IMAGE_MODALITIES = frozenset({"OT", "SR", "PR", "KO"})
# Angiography is acquired on the same scanner as its modality and is read with its tools (#186).
_MODALITY_ALIASES = {"CTA": "CT", "MRA": "MR"}


def _registry_modalities(modality: str) -> list[str]:
    """The registry keys a study's modality names, in order, each once (#186).

    The event's `modality` is Orthanc's ModalitiesInStudy, which is multi-valued: a chest study
    that also holds our evidence capture reads "CR\\OT". Split as triage does, on DICOM's
    backslash and on commas, drop the non-image values and read CTA and MRA as CT and MR.
    """
    keys: list[str] = []
    for value in re.split(r"[\\,]", (modality or "").upper()):
        key = _MODALITY_ALIASES.get(value.strip(), value.strip())
        if key and key not in _NON_IMAGE_MODALITIES and key not in keys:
            keys.append(key)
    return keys


def select_tools(modality: str, description: str) -> list[str]:
    """Return the tool list for a given modality and study description.

    Collects tools from every matching body-part key (deduped, in registry
    order) so multi-region studies run all applicable regional tools, not
    just the first match. A region matches on its key, any of its aliases
    (#63) or a word that means it on this modality (#240). Falls back to "*"
    when no body-part key matches. A study with
    several image modalities gets the tools of each, in the order they are
    named (#186).
    """
    tools: list[str] = []
    for key in _registry_modalities(modality):
        for tool in _select_for_modality(key, description):
            if tool not in tools:
                tools.append(tool)
    return tools


def _select_for_modality(modality: str, description: str) -> list[str]:
    """select_tools for one registry key."""
    desc = (description or "").lower()
    by_mod = _REGISTRY.get(modality, {})
    matched: list[str] = []
    for key, tools in by_mod.items():
        if key != "*" and _matches_region(desc, key, modality):
            for tool in tools:
                if tool not in matched:
                    matched.append(tool)
    if matched:
        return matched
    return by_mod.get("*", [])

"""Negation-aware critical-term detection for the deterministic safety scanners (#78).

Two scanners derive `criticalFlags` / the unflagged-critical WARN deterministically -- the impression
agent's keyword scan and report-verification's `critical_finding_unflagged` rule. They are the
audit-able, model-free trigger that FAILs `critical-comm-required`, opens the sign-off ladder, and
pages physicians, and the fallback whenever the LLM impression path is off or down. Both had the
same blind spot: no negation handling. A real NORMAL chest report is written as pertinent negatives
-- "No pneumothorax, pleural effusion, or focal consolidation" -- and a bare `\\bpneumothorax\\b`
match on that text flags every normal study, FAILs verification, and parks the whole cohort at the
sign-off gate paging the ladder.

This module is the shared negation window. It lives in the shared lib, NOT in either agent, because
Golden rule 4 forbids one agent importing another -- but each agent keeps its OWN critical
vocabulary (they differ on purpose) and passes it in here. Pure and deterministic: same text in ->
same terms out, no I/O, no clock (Golden rule 5), so a flag is reproducible from the report alone.

DESIGN BIAS: conservative suppression. These scanners page people, so a FALSE NEGATIVE (missing a
real finding) is far worse than a FALSE POSITIVE (an over-flag a human dismisses). Suppression
therefore needs a TIGHT, explicit reading; anything ambiguous stays ASSERTED. This is regex-grade
negation tuned for radiology dictation / MIMIC report style, deliberately NOT clinical NLP.

RESIDUAL POLICY (#78's own acceptance model: "fix or consciously accept; residuals go in the
run-book"). Every scope rule below exists because a realistic dictation sentence was REPRODUCED
returning the wrong result against an earlier cut of this module; each such sentence is pinned in
tests/test_negation.py. Regex-grade negation has a long tail by construction; the tail that
remains is accepted as residual and its SYSTEMATIC measurement is the #68 cohort-wide validation
table (build item 2), not further sentence-by-sentence patching. When a residual is found: add the
sentence to the test file, fix if mechanical, otherwise document it in the run-book. The invariant
that must never regress: an over-flag is tolerated, an under-flag (a present finding silenced) is
the failure class that matters.

THE SCOPE MODEL:

  * Clause = bounded by sentence punctuation ([.;:]), parentheses, and spaced or doubled dashes
    (see _BOUNDARY). NEWLINES ARE NOT boundaries -- reports hard-wrap mid-sentence, so
    find_asserted_terms collapses them to spaces first. Negation never crosses a clause.
  * Within a clause, a PRE-cue ("no", "without", ...) governs its own COMMA-SEGMENT fully -- that is
    what keeps "no A, B, or C" suppressing B and C -- but reaches a LATER segment only if that
    segment still reads as part of the list: it starts with or/and/nor, or it is a bare noun phrase.
    A later segment that ASSERTS ("..., large pneumothorax PRESENT", "..., moderate hemorrhage
    IDENTIFIED") is a new statement, and the finding is real. Without the comma before the last
    item ("no A, B or C is seen") B and C share one segment, which is still the list when an or/nor
    joins items that are all bare once its closing verb ("is seen") is set aside, and no item after
    the cue's own segment opens with "a", "the", "her" or a number word, or holds a hedge word, a
    question mark or an adverb ("no A, a B or C is present", "no A, a B, C or D is present", "no A,
    ?B or C is present", "no A, B or C may be present" and "no A, B or C probably present" are new
    statements). An item that opens with a preposition or a linking word is an aside or a new
    statement as well ("no A, ON THE OTHER HAND, B or C is seen", "no A, INSTEAD B or C is seen"). The negative must still be open too: the cue's own segment holds no verb after the
    cue and ends in no other predicate ("no A IS SEEN, B or C is present" and "no A VISIBLE, B or C
    is present" say two things), and no study word stands in that segment or between it and the last
    items ("no PRIORS, pneumothorax or pneumomediastinum is seen" and "no HISTORY provided,
    pneumothorax or hemorrhage is present" list no findings).
  * A cue that governs a COMPARISON/META noun is not negating the finding: "no significant CHANGE in
    the large pneumothorax" asserts a stable, present pneumothorax. The cue is voided.
  * A cue that governs something LINKED to the finding does not negate the finding: "no midline shift
    FROM THE hemorrhage", "no flow DISTAL TO THE occlusion" (see _LINKED).
  * A HEDGED rule-out asserts: "CANNOT rule out dissection" is a live concern that must page, not a
    negation. Bare "rule out pneumothorax" (the indication/query form) still suppresses.
  * A POST-cue ("...has resolved", "...not identified") is voided when it refers to a PRIOR study
    ("not seen on the PRIOR study") or is overturned later in the clause ("not seen previously BUT
    is now PRESENT") -- mirror of the pre-side adversative reset.
  * A clause that says as a whole that the finding WENT AWAY ("the previously seen pneumothorax is no
    longer seen", "interval resolution of the pneumothorax") negates it, but only when every word of
    the clause is a known one (see _GONE_WHEN) and the sentence ends with the clause.
"""
from __future__ import annotations

import re
from typing import Iterable

# A clause/sentence boundary. Negation never reaches across one of these. A period inside a
# measurement ("1.5 cm") can over-split, but a critical term rarely sits mid-decimal, and
# over-splitting only ever makes the scanner MORE likely to assert (safe direction). The one reading
# for which that does not hold is _says_gone, which wants a whole clause made of known words: a
# clause cut short would hide the words that follow. It is asked only for a clause that runs to the
# end of its sentence (see _split_clauses). Boundaries:
#   * sentence punctuation [.;:] -- the colon bounds scope too ("negative for dissection:
#     incidental pulmonary embolism" reports the embolism);
#   * parentheses -- an aside is its own scope ("(no previous imaging available)" must not
#     negate the finding the sentence exists to report);
#   * a spaced dash or an unspaced DOUBLE dash ("No acute fracture--large pneumothorax present");
#     a single unspaced hyphen is a compound/range ("T10-T12", "follow-up") and is not.
# NEWLINES ARE NOT BOUNDARIES: MIMIC-style reports hard-wrap mid-sentence ("Cannot\nrule out
# aortic dissection"), so find_asserted_terms collapses them to spaces before splitting.
_BOUNDARY = re.compile(r"[.;:()\[\]]|\s[-–—]{1,2}\s|[-–—]{2,}")

# Adversative / polarity-flip cues. A pre-negation before one of these does NOT reach a term after
# it: "no acute process BUT a large pneumothorax" asserts the pneumothorax. EXCEPTIVE connectors
# belong here too -- "no acute abnormality WITH THE EXCEPTION OF a small subdural hemorrhage" /
# "OTHER THAN a small apical pneumothorax" assert the exception, which is the sentence's only
# content ("exception of" is spelled out because \bexcept\b cannot match "exception").
_ADVERSATIVE = re.compile(
    r"\b(?:but|however|although|though|except|exception\s+of|other\s+than|apart\s+from|"
    r"save\s+for|aside\s+from|otherwise|rather|yet)\b", re.I)

# PRE-negation: a cue BEFORE the term negates it (subject to the scope rules below). Kept tight on
# purpose (see module docstring). "rule out"/"r/o" is the indication-context query form
# ("r/o pneumothorax" is a question, not a finding). Bare "not" is deliberately excluded -- it is
# too broad ("not only a pneumothorax but...") and would suppress real findings.
# ORDER IS LOAD-BEARING: re alternation is first-listed-wins at a given position, so the longer
# "no evidence of / no signs of" phrases are listed BEFORE the bare "no" and win -- which matters
# because the cue's END feeds the meta-noun {0,4}-qualifier window in _cue_is_void. The effect
# shows once the long cue's words would exhaust that window: "no evidence of definite significant
# interval change in the pneumothorax" voids (asserts the pneumothorax) with the long cue, but
# under bare-"no"-first the five intervening words overrun the window and the sentence would
# wrongly suppress. Either way a plain negative suppresses; the long forms exist so the window
# starts after the whole phrase.
_PRE_NEGATION = re.compile(
    r"\b(?:no\s+evidence\s+(?:of|for)|no\s+(?:sign|signs)\s+of|no|without|negative\s+for|"
    r"free\s+of|absence\s+of|rule\s+out|ruled\s+out|r/o)\b", re.I)

# A cue governing a COMPARISON/META noun is not negating a finding: "no significant CHANGE in the
# large pneumothorax" states the (present) pneumothorax is stable; "no interval ENLARGEMENT of the
# known mass" presupposes the mass; "no longer any DOUBT about the pneumothorax" asserts it
# outright. The nouns here all PRESUPPOSE the finding exists (its change/size/resolution is what is
# being negated) -- which is exactly why "development"/"evidence" are NOT here: "no interval
# development of pneumothorax" negates the finding itself. Up to four qualifier words (hyphens
# included: "short-term") may sit between the cue and the meta noun.
_META_AFTER_CUE = re.compile(
    r"^\s*(?:[\w-]+\s+){0,4}(?:change|changes|improvement|worsening|progression|regression|"
    r"difference|doubt|comparison|enlargement|increase|decrease|reduction|resolution|extension|"
    r"growth|migration|displacement)\b", re.I)

# A list whose cue's own segment names the study, the comparison or the request is not a list of
# negated findings: in "NO PRIORS, pneumothorax or pneumomediastinum is seen", "NO PRIOR CT of the
# chest, hemorrhage or mass is present", "NO CONTRAST given, pneumothorax or hemorrhage is seen" and
# "NO HISTORY provided, pneumothorax or hemorrhage is present" the findings are a new statement,
# which the list reading would drop. One such word anywhere in that segment is enough, since every
# list of whole phrases missed the next way of saying it. "Effusion no LONGER seen, pneumothorax or
# hemorrhage is present" speaks of the prior study too. It is checked only in the list reading (see
# _pre_negated): as a void cue it also reached past the list, and "study performed WITHOUT
# CONTRAST, limiting evaluation for pulmonary embolism" raised a pulmonary embolism flag. With a
# comma before "or" the findings are dropped as list items, as they were before the list reading.
# The price is the over-flag the sentence had before the list reading wherever a finding's own name
# holds such a word: "no CONTRAST extravasation, pneumothorax or hemorrhage is seen" raises both.
# "No prior pneumothorax" still negates: the finding is in the cue's own segment. A study word in a
# segment between the cue's and the last items' counts as well: "no midline shift, PRIOR STUDY not
# available, hemorrhage or mass is seen" is a new statement after the aside. Any name in -gram,
# -graphy or -scopy is a study word but "bronchogram": "no air BRONCHOGRAMS" names a finding.
_STUDY_WORD = re.compile(
    r"\b(?:priors?|previous|comparisons?|contrast|gadolinium|history|indication|information|"
    r"stud(?:y|ies)|exams?|examinations?|imaging|images?|films?|radiographs?|x-?rays?|scans?|views?|"
    r"reports?|records?|details|data|baseline|requests?|referral|cxr|ct[av]?|ctpa|hrct|mr[iav]?|mrcp|pet|"
    r"ultrasounds?|us|(?!bronchogra)\w+(?:gra(?:ms?|phy)|scopy)|longer)\b", re.I)

# A HEDGE before a rule-out cue flips it into an assertion of live concern: "CANNOT rule out aortic
# dissection" must page -- and so must "cannot COMPLETELY rule out" and "cannot, HOWEVER, rule out":
# up to two adverb/qualifier words (commas attached or not) may sit between the hedge and the cue.
# The bare "to" alternative is deliberate: "recommend CTA TO rule out dissection" is an active
# recommendation about a live concern, not the bare indication query, and over-flagging it is the
# tolerated direction. Checked against the 40 chars before the cue.
_HEDGE_BEFORE_RULEOUT = re.compile(
    r"\b(?:cannot|can\s*not|can't|unable\s+to|difficult\s+to|impossible\s+to|not\s+(?:possible|able)\s+to|"
    r"failed?\s+to|to)[,;]?\s+(?:[\w-]+[,;]?\s+){0,2}$|\b(?:cannot|can\s*not|can't)\s*$", re.I)
_RULEOUT_CUE = re.compile(r"^(?:rule\s+out|ruled\s+out|r/o)$", re.I)

# POST-negation: a cue just AFTER the term negates it ("pneumothorax has resolved", "pneumothorax is
# absent", "pneumothorax not identified"). Allow a few filler/linking words between the term and the
# cue, but no further -- a distant "resolved" belongs to a different finding. Two hard limits, each
# from a reproduced false negative:
#   * the window never crosses a COMMA: in "Large left pneumothorax, resolved right effusion" the
#     "resolved" heads the NEXT finding's noun phrase, not this one's;
#   * "not seen" is not a negation when it heads an infinitive: "not seen TO have enlarged" negates
#     the growth, not the finding.
_POST_NEGATION = re.compile(
    r"^[^\w,;.]*(?:(?:is|are|was|were|has|have|had|been|now|appears?|seen|identified|which|that)\s+){0,3}"
    r"(?:resolved|ruled\s+out|excluded|absent|none|not\s+seen(?!\s+to\b)|not\s+identified|not\s+present)\b", re.I)

# A post-negation that talks about a PRIOR study is not negating the CURRENT one: "not seen on the
# prior study", "excluded on the preoperative CT". Checked in the clause tail after the term.
_PRIOR_REFERENCE = re.compile(r"\b(?:prior|previous|previously|preoperative|earlier|preceding)\b", re.I)

# Tokens that mark a comma-segment as a NEW STATEMENT about a present finding rather than a
# continuation of a negated list. Three families, each forced by a reproduced false negative:
#   * presence/copula verbs ("..., large pneumothorax PRESENT", "..., moderate hemorrhage
#     IDENTIFIED") including persistence/re-demonstration stems ("persistent", "redemonstration");
#   * HEDGED-CONCERN vocabulary ("..., findings CONCERNING for PE", "POSITIVE for embolism") --
#     the live-concern phrasings are precisely the ones that must page. A hedge is doubt, not a
#     negation: without the hedge words "No pleural effusion, POSSIBLE pneumothorax." and "No
#     midline shift, hemorrhage CANNOT be excluded." read as bare list items and raised no flag,
#     and so did "No pleural effusion, PROBABLY pneumothorax." (#224). APPARENT at the end of a
#     segment closes a negated list instead ("no consolidation, effusion or pneumothorax APPARENT"
#     is a normal report);
#   * SIZE/measurement ("..., 2 CM right apical pneumothorax", "..., TRACE pneumothorax") --
#     nobody writes a size on a finding they are negating.
# Also used to overturn a post-negation after an adversative ("not seen previously, but NOW LARGE").
_ASSERTION = re.compile(
    r"\b(?:is|are|was|were|present|persist\w*|remains?|remained|seen|identified|noted|"
    r"(?:re)?demonstrat\w*|visuali[sz]\w*|stable|unchanged|new|now|again|residual|increased|"
    r"increasing|enlarging|enlarged|worsened|worsening|large[rst]?|small|moderate|trace|tiny|"
    r"minimal|extensive|massive|concerning|suspicious|worrisome|compatible|consistent|suggestive|"
    r"positive|probabl[ey]|likely|possibl[ey]|possibilit(?:y|ies)|questionabl[ey]|question\s+of|"
    r"presum(?:ed|ably)|perhaps|maybe|apparent(?:ly|(?!\s*$))|potential(?:ly)?|favou?r(?:s|ed|ing)?|"
    r"suspect(?:ed)?|equivocal|concerns?|subtle|indeterminate|cannot|can\s+not|can[’']?t|"
    r"not\s+(?:be\s+)?(?:(?:entirely|completely|definitely|definitively|fully)\s+)?(?:excluded|ruled\s+out)|"
    r"(?:unable|difficult)\s+to\s+(?:exclude|rule\s+out)|versus|vs|differential|"
    r"(?:may|might|could)\s+(?:represent|reflect|indicate))\b|\d",
    re.I)

# A negated-list tail: "no A, B, OR C is seen" keeps C negated even though its segment carries an
# assertion verb -- the verb belongs to the whole negated disjunction. ONLY or/nor: an "and" that
# introduces a full asserting statement ("no effusion, AND a large pneumothorax IS PRESENT") is a
# new clause and falls through to the assertion check (a bare "no A, B, and C" still has no
# assertion token, so it stays a negated list).
_LIST_TAIL = re.compile(r"^\s*(?:or|nor)\b", re.I)

# The same list with no comma before its last item, as it is often dictated: in "no
# consolidation, effusion OR pneumothorax IS IDENTIFIED" the last two items share one segment, and
# its closing verb made both read as a new statement, so a normal chest report raised a
# pneumothorax. Inside a segment an or/nor still joins list items, and a verb that ENDS the segment
# belongs to the whole list (see _pre_negated). Anything after that verb ("is seen ON THE LEFT")
# keeps the segment read as before. The verbs are the ones impression-generation's #140 check
# reads as closing a plain negative, so the two read such a list alike. The "or" of a set phrase
# joins no items: "no midline shift, hemorrhage WITH OR WITHOUT edema is seen" asserts the hemorrhage.
_LIST_OR = re.compile(r"\b(?:or|nor)\b", re.I)
_SET_PHRASE_OR = re.compile(r"\b(?:with\s+or\s+without|whether\s+or\s+not|more\s+or\s+less|or\s+so)\b", re.I)
_SEEN = r"seen|identified|noted|present|demonstrated|visuali[sz]ed|appreciated|evident|detected|observed|found"
_LIST_CLOSER = re.compile(rf"\s+(?:(?:is|are|was|were)\s+)?(?:{_SEEN})\s*$", re.I)

# A verb in the cue's own segment closes the negative there: "no midline shift IS SEEN, hemorrhage
# or mass is present" says two things, and the second verb asserts its findings, as it did before
# the list reading. The verb has to follow a word, so "no EVIDENT fracture, hemorrhage or mass is
# seen" is still a list. Any other predicate closes the negative too when it ends the segment, or
# stands before a place or a time there: "no midline shift VISIBLE", "no midline shift REPORTED on the
# left", "no lab values PROVIDED". Those are the words in -ed, -able and -ible, and a few more.
# "Bleed", "bed", "seed", "mandible" and "table" are nouns, "related to" describes the finding, and
# "no acute DISPLACED fracture" does not end in its participle. Such a word closes a later item as
# well: "no midline shift, effusion VISIBLE, hemorrhage or mass is seen".
_PREDICATE = (
    r"(?!(?:\w*bleed|bed|seed|mandible|table|related)\b)"
    r"(?:\w+ed|\w+[ai]ble|shown|given|done|apparent|exists?|occurs?|remaining|persisting)"
    r"(?=\s*$|\s+(?:on|in|at|by|to|today|here|now|currently|yet)\b)")
_CUE_CLOSED = re.compile(
    rf"\w\s+(?:(?:is|are|was|were|has|have|had|remains?|appears?|persists?|developed|{_SEEN})\b|"
    rf"{_PREDICATE})", re.I)
_ITEM_CLOSED = re.compile(rf"\w\s+{_PREDICATE}", re.I)

# An item that opens with a determiner or a number word, or holds a hedge word or a question mark, is
# not a list item: "no midline shift, A hemorrhage or mass is present", "no midline shift, FOUR
# hemorrhages or infarcts are seen", "no midline shift, HER KNOWN hemorrhage or mass is seen" and "no
# pleural effusion, POSSIBLE pneumothorax or bulla is seen" are new statements, and their closing
# verb asserts them, as it did before the list reading. So is a hedge or an adverb anywhere in an
# item, in front of the closing verb too: "no pleural effusion, pneumothorax or bulla MAY be
# present", "... PROBABLY present", "... MUST be present", "... HOWEVER is seen", "no pleural
# effusion, pneumothorax or PERHAPS bulla is seen". An adverb is any word in -ly but "-megaly",
# "anomaly" and "early", which name or describe a finding: "no effusion, pneumothorax or
# cardiomegaly is seen" is still a list. "Can be seen" and "has been identified" still close a list.
# "Clearly seen" and "definitely identified" do not, and keep the over-flag they had before the list
# reading. An item of a segment before the last one counts as well: "no midline shift, A hemorrhage,
# mass or infarct is seen" is a new statement from "a" on. A word that only describes the finding,
# such as "acute" or "scattered", tells nothing: a "no" lists such items too, so it stays an item.
_NOT_A_LIST_ITEM = re.compile(
    r"^\s*(?:an?|the|this|that|these|those|there|either|some|another|both|his|her|its|their|patient[’']?s|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozens?|single|solitary|couple|lots|few|"
    r"several|multiple|numerous|many|various|innumerable|countless)\b|\?|"
    r"\b(?:possibl[ey]|questionabl[ey]|question|quer(?:y|ied)|suspected|suspicion|uncertain|unclear|subtle|"
    r"faint|vague|borderline|equivocal|presumptive|tentative|conceivable|plausible|putative|doubtful|"
    r"suggest\w*|keeping\s+with|believed|thought|felt|considered|interpreted|assumed|reported|known|evolving|"
    r"may|might|could|appears?|seems?|"
    r"still|also|must|would|should|will|perhaps|maybe|however|though|indeed|else|even|today|"
    r"(?!\w*megaly\b|anomaly\b|early\b)\w+ly)\b", re.I)

# An item that opens with a preposition or a linking word is an aside or a new statement, not a list
# item: "no midline shift, ON THE OTHER HAND, hemorrhage or mass is seen", "no midline shift, IN THE
# INTERIM hemorrhage or mass is seen" and "no pleural effusion, INSTEAD pneumothorax or bulla is
# seen" assert their findings, as they did before the list reading. Only the opening word counts: a
# place after the finding ("hemorrhage ON THE LEFT or mass") still reads as an item. A describing
# word with a hyphen ("POST-traumatic", "IN-situ") is no preposition, and "without" is a cue.
_ITEM_OPENS_ASIDE = re.compile(
    r"^\s*(?:(?:about|above|according|across|after|against|along|amid|among|around|as|at|based|because|"
    r"before|behind|below|beneath|beside|besides|between|beyond|by|compared|contrary|despite|due|during|"
    r"following|for|from|given|in|inside|into|like|near|of|off|on|onto|outside|over|per|regarding|"
    r"relative|since|status|post|through|throughout|to|towards?|under|underneath|unlike|until|upon|via|"
    r"with|within|plus|minus|"
    r"then|instead|nonetheless|nevertheless|moreover|furthermore|meanwhile|thus|hence|therefore|so|here|"
    r"anyway|likewise|overall|while|whilst|whereas|when|where|if|once|unless|too|first|second|third|next|"
    r"note|but|rather|yet|otherwise|although)\b(?!-)|s/p\b)", re.I)

# A "NO" THAT IS ABOUT SOMETHING ELSE. "No midline shift FROM THE subdural hemorrhage", "no hemorrhage
# WITHIN THE infarct" and "no flow DISTAL TO THE occlusion" deny the shift, the hemorrhage and the flow.
# The finding at the end is there, named as the cause or the place of what is denied. A report that
# named it only so raised no flag for it.
#
# The words right before the finding decide: a linking word, then "the" or a word like it, then at most
# five words that describe the finding. After "despite" and "in the setting of" the "the" can be missing.
# "OF the" and "FOR the" count only after a word of a short list ("no EXPANSION of the hemorrhage", "no
# SOURCE for the hemorrhage"), because "no evidence OF THE pneumothorax" and "no recurrence OF THE mass"
# do deny it. "WITH the" and "at the SITE OF the" are left out for the same reason: "no lucency compatible
# WITH THE fracture", "no abnormality at the SITE OF THE mass".
#
# The sentence reads as before, and raises nothing, when a describing word says that the finding is past,
# gone, or only suspected or felt ("the PRIOR fracture", "the RESECTED mass", "the PALPABLE mass"), when
# what is denied is a rest of it ("no RESIDUAL air from the pneumothorax"), and when the name goes on
# after the finding ("no bleeding from the mass BIOPSY", "no defect in the embolism PROTOCOL").
#
# Only a caller whose terms name findings asks for this reading (findings=True in find_asserted_terms).
_LINK = (
    r"(?:from|due\s+to|secondary\s+to|caused\s+by|because\s+of|owing\s+to|attributable\s+to|related\s+to|"
    r"as\s+a\s+result\s+of|associated\s+with|accompanying|complicating|causing|"
    r"responsible\s+for|explain(?:s|ing)?|account(?:s|ing)?\s+for|"
    r"in|within|inside|into|around|surrounding|through|across|along|near|beside|next\s+to|adjacent\s+to|"
    r"beneath|underneath|under|underlying|over|overlying|behind|above|below|beyond|besides|in\s+addition\s+to|"
    r"distal\s+to|proximal\s+to|"
    r"(?:expansion|propagation|spread|rupture|transformation|conversion|enhancement|angulation|healing|union|"
    r"recanali[sz]ation|reperfusion|complications?|source|cause|a?etiology|lumen)\s+of|"
    r"(?:source|cause|explanation|reason|a?etiology|treatment|placed|needed|required)\s+for)")
_NOT_A_DESCRIPTION = (                              # these end the name, or say it is not there now
    r"(?:prior|previous|past|old|remote|former|earlier|resolved|healed|resected|removed|excised|ablated|evacuated|"
    r"drained|treated|repaired|palpable|palpated|felt|reported|alleged|suspect\w*|question\w*|quer(?:y|ied)|"
    r"possibl[ey]|probabl[ey]|likely|potential(?:ly)?|presum\w*|"
    r"or|nor|if|as|than|to|of|for|with|on(?!\s+chronic)|in|at|by|from|into|after|before|since|post|status|"
    r"and(?!\s+(?:sub|epi|extra|intra|left|right))|not|is|are|was|were|has|have|had|be|been|may|might|could|"
    r"can|cannot|should|would|will|that|which|who|whose|when|where|while|suggestive|"
    r"(?!(?:heal|enhanc|enlarg|obstruct|occlud|evolv|exist|underly|expand|cavitat|grow|bleed|persist|remain)ing\b)"
    r"\w+ing)")
_LINKED = re.compile(
    rf"\b(?:{_LINK}\s+(?:the|this|that|these|those|his|her|their|known)|"
    r"despite|in\s+(?:spite|the\s+setting)\s+of)\s+"
    rf"(?:(?!{_NOT_A_DESCRIPTION}\b)[\w'’-]+\s+){{0,5}}$", re.I)
_REST_OF_IT = re.compile(r"\b(?:residual|residua|remaining|remnants?|sequelae?|longer)\b", re.I)
_NAME_ENDS = re.compile(
    rf"\s*(?:$|[^\w\s-]|(?:and|or|nor|but|is|are|was|were|has|have|had|{_SEEN}|described|on|in|at|of|with|within|"
    r"from|to|into|since|after|as|by|which|that|itself|today|now|again|currently|there|above|below|near|along|"
    r"over|under|between|for|during|while|when|where|however|measuring|involving|extending)\b)", re.I)

# A FINDING THAT WENT AWAY (#78). A follow-up report says so in more ways than _POST_NEGATION reads:
# "The previously seen right pneumothorax is NO LONGER SEEN", "... is NOT VISUALIZED on this study",
# "... has COMPLETELY RESOLVED", "Interval RESOLUTION OF the right pneumothorax". Each of them raised
# the critical flag of the very finding it says is gone. They count only when the whole clause says
# this and every word in it is one of the words below, so that no other word can change what it says.
# Any other clause reads as before and keeps the flag: "the midline shift FROM the hemorrhage is no
# longer seen", "no longer seen AS CLEARLY", "no longer seen today EXCEPT at the base", "NEAR complete
# resolution of the pneumothorax", "not visualized on this LATERAL view". A word for one state of the
# finding is left out on purpose: when the LARGE, the TENSION or the ACTIVE one is no longer seen, a
# small, a simple or an old one can still be there.
#
# The clause must also run to the end of its SENTENCE (see _split_clauses). A clause that stops at a
# bracket, a dash, a semicolon or a colon is only the first part of one, and the rest can take it
# back: "is no longer seen (EXCEPT AT THE APEX)", "interval resolution of the pneumothorax - A SMALL
# APICAL RIM REMAINS", "is not visualized on this study; LIMITED BY POSITIONING". Those keep the flag.
#
# In the list of words after "after", "since" and the like, every word is an alternative of its own:
# "chest ct scan" is read one way only, as three words. When "chest ct" and "ct scan" were also
# alternatives, each could be read in two ways, and a clause that repeated them took twice as long
# for each repeat (seconds from about twenty).
_GONE_STUDY_WORD = r"(?:study|exam(?:ination)?|radiographs?|x-?rays?|films?|images?|imaging|scan|ct|mri|cxr)"
_GONE_STUDY = rf"(?:(?:chest|head)\s+)?(?:ct\s+scan|{_GONE_STUDY_WORD})"
_GONE_WHEN = (                                      # when it was looked for, or since when it is gone
    r"(?:today|currently|now|(?:on|in|at)\s+(?:this|today[’']s|(?:the\s+)?(?:current|present|interval))"
    rf"(?:\s+(?:{_GONE_STUDY}|time))?|"
    r"(?:after|following|since|status\s+post|s/p|compared\s+(?:with|to))"
    r"(?:\s+(?:the|a|an|of|(?:right|left)(?:-sided)?|chest|pigtail|pleural|tube|catheter|drain|placement|"
    r"insertion|removal|drainage|evacuation|surgery|procedure|prior|previous|most|recent|"
    rf"head(?=\s+{_GONE_STUDY_WORD})|{_GONE_STUDY_WORD}))+)")   # "head" only in front of a study
_GONE_FINDING = (                                   # the words in front of the finding
    r"(?:(?:the|a|an|this|that|previous(?:ly)?|prior|recent(?:ly)?|earlier|known|seen|noted|identified|"
    r"described|demonstrated|visuali[sz]ed|reported|questioned|questionable|suspected|possible|small|"
    r"tiny|trace|minimal|subtle|faint|residual|(?:right|left)(?:-sided)?|bilateral|biapical|apical|basal|"
    r"basilar|lateral|medial|anterior|posterior|upper|lower|middle|lobe|lung|pulmonary|segmental|"
    r"subsegmental|subdural|epidural|subarachnoid|intraventricular|intraparenchymal|intracranial|"
    r"retroperitoneal)\s+)*")
_GONE_SEEN = rf"(?:{_SEEN}|visible|apparent)"
_GONE_BEFORE = re.compile(
    rf"^\s*(?:{_GONE_WHEN}\s*,?\s+)?(?:(?P<resolution>(?:there\s+(?:is|has\s+been)\s+)?"
    rf"(?:(?:interval|complete(?:ly)?|full(?:y)?)\s+){{0,2}}(?:resolution\s+of|resolved))\s+)?"
    rf"{_GONE_FINDING}$", re.I)
_GONE_AFTER = re.compile(
    r"^(?:\s+(?:previously\s+)?(?:seen|noted|identified|described|demonstrated|visuali[sz]ed|reported)"
    rf"(?:\s+previously|\s+on\s+(?:the\s+)?(?:prior|previous|earlier)\s+{_GONE_STUDY})?)?"
    r"(?:\s+(?:is|are|was|were|has|have|been|now)){0,3}"
    rf"\s+(?:no\s+longer\s+{_GONE_SEEN}|not\s+{_GONE_SEEN}|(?:completely|fully|entirely|since)\s+resolved)"
    rf"(?:\s+{_GONE_WHEN})*\s*$", re.I)
_GONE_WHEN_ONLY = re.compile(rf"^(?:\s+{_GONE_WHEN})*\s*$", re.I)

# Segment dividers inside a clause: a comma, or a bare "and" -- transcription drops the comma
# ("No pleural effusion and a large right pneumothorax is present"), and the and-joined statement
# must get the same assertion re-anchoring the comma form gets.
_SEGMENT_DIV = re.compile(r",|\band\b", re.I)

# Plural morphology: findings are routinely dictated quantified-plural ("bilateral pulmonary
# EMBOLI", "multifocal HEMORRHAGES", "bilateral PNEUMOTHORACES", "multiple MASSES") and an
# exact-singular \b<term>\b is blind to the whole class. Regular plurals get (e?s)?; the two
# irregulars in the scanners' vocabularies are spelled out.
_IRREGULAR_PLURALS = {
    "embolism": r"embolism|embolisms|emboli",
    "pneumothorax": r"pneumothorax|pneumothoraces",
}


def _term_pattern(term: str) -> "re.Pattern[str]":
    t = str(term).lower()
    body = _IRREGULAR_PLURALS.get(t, rf"{re.escape(t)}(?:e?s)?")
    return re.compile(rf"\b(?:{body})\b")


def _split_clauses(text: str) -> list[tuple[str, bool]]:
    """Break text into clauses on sentence boundaries. Commas are NOT clause boundaries -- comma
    scope is handled segment-wise inside _is_asserted, so a pertinent-negative list ("no A, B, or
    C") keeps its leading "no" while an appended new statement ("..., large B present") does not.

    Each clause comes with whether its SENTENCE ends there too: at a period or at the end of the
    text. After a bracket, a dash, a semicolon or a colon the sentence goes on (see _says_gone)."""
    clauses, start = [], 0
    for cut in _BOUNDARY.finditer(text):
        clauses.append((text[start:cut.start()], cut.group() == "."))
        start = cut.end()
    clauses.append((text[start:], True))
    return clauses


def _cue_is_void(clause: str, cue: re.Match) -> bool:
    """A matched pre-cue that is not actually negating a downstream finding."""
    after = clause[cue.end():]
    if _META_AFTER_CUE.search(after):
        return True  # "no <significant> change/improvement/doubt ..." -- the finding is present
    if _RULEOUT_CUE.match(cue.group(0).strip()) and _HEDGE_BEFORE_RULEOUT.search(clause[max(0, cue.start() - 40):cue.start()]):
        return True  # "cannot/unable to ... rule out <finding>" -- a live concern, must page
    return False


def _about_something_else(clause: str, cue_end: int, start: int, end: int) -> bool:
    """Is the term at [start, end) only the cause or the place of what the cue negates (see _LINKED)?"""
    link = _LINKED.search(clause, max(cue_end, start - 200), start)
    return bool(link and not _REST_OF_IT.search(clause, cue_end, link.start()) and _NAME_ENDS.match(clause, end))


def _pre_negated(clause: str, start: int, end: int, findings: bool) -> bool:
    """Does an effective pre-cue govern the term at [start, end) in this clause?"""
    pre = clause[:start]
    # An adversative resets polarity: only cues AFTER the last adversative can govern the term.
    breaks = list(_ADVERSATIVE.finditer(pre))
    scope_from = breaks[-1].end() if breaks else 0

    cues = [c for c in _PRE_NEGATION.finditer(clause) if scope_from <= c.start() < start
            and not _cue_is_void(clause, c)]
    if not cues:
        return False

    # Segment scope. A cue governs its own segment fully; it reaches a LATER segment only if that
    # segment still reads as part of the negated list (starts with or/nor, or asserts nothing).
    # Segments are bounded by commas OR a bare "and" (transcription drops the comma), on BOTH
    # sides: in "no A, B, or C is seen" the "is seen" belongs to C's segment, and must not leak
    # into B's and make B look like a new positive statement.
    last_cue = cues[-1]
    if findings and _about_something_else(clause, last_cue.end(), start, end):
        return False
    pre_divs = [m.end() for m in _SEGMENT_DIV.finditer(clause, 0, start)]
    segment_start = pre_divs[-1] if pre_divs else 0
    if last_cue.start() >= segment_start:
        return True  # cue inside the term's own segment -- "no pneumothorax is seen" stays negated
    nxt_div = _SEGMENT_DIV.search(clause, start)
    segment = clause[segment_start: nxt_div.start() if nxt_div else len(clause)]
    if _LIST_TAIL.match(segment):
        return True  # "..., or focal consolidation is seen" -- the coordinator keeps it in the list
    # The reach also ends at a segment BETWEEN the cue's and the term's that asserts: the clause
    # turned into a positive statement there, and the term carries it on (#184). "No pleural
    # effusion, LARGE right and left pneumothorax" splits on the "and", so the term's own segment
    # is a bare "left pneumothorax"; "No consolidation, large right effusion IS NOTED, and
    # pneumothorax" asserts in the segment before the term's. Both read as negated before. A term
    # whose own segment starts with or/nor was already kept in the list above.
    dividers = list(_SEGMENT_DIV.finditer(clause, last_cue.end(), start))
    between = [clause[left.end():right.start()] for left, right in zip(dividers, dividers[1:])]
    if any(_ASSERTION.search(part) for part in between):
        return False
    # The list's last items with no comma between them: "no A, B or C is seen" reads as "no A, B,
    # or C is seen" does, but only when every item after the cue's own segment is bare once the
    # closing verb is set aside, none of them is _NOT_A_LIST_ITEM, _ITEM_CLOSED or _ITEM_OPENS_ASIDE,
    # the cue's own segment is not _CUE_CLOSED, and no _STUDY_WORD stands before the term's segment.
    # "no A, a NEW B or C is present", "no A, A B or C is present", "no A, A B, C or D is present",
    # "no A IS SEEN, B or C is present", "no A, more or less STABLE B", "no A, ON THE OTHER HAND, B or
    # C is seen" and "no PRIOR CT, B or C is present" are still new statements. The rest of an "and/or" is never read as the list: its "and" divides, so
    # in "no A, a B AND/OR C is seen" the term's segment is "/or C is seen".
    closer = _LIST_CLOSER.search(segment)
    body = segment[:closer.start()] if closer else segment
    cue_divs = [m.end() for m in _SEGMENT_DIV.finditer(clause, 0, last_cue.start())]
    cue_start = cue_divs[-1] if cue_divs else 0
    if (_LIST_OR.search(body) and not _SET_PHRASE_OR.search(body) and not segment.lstrip().startswith("/")
            and not _CUE_CLOSED.search(_SEGMENT_DIV.split(clause[last_cue.end():start])[0])
            and not _STUDY_WORD.search(clause[cue_start:segment_start])
            and not any(_ASSERTION.search(item) or _NOT_A_LIST_ITEM.search(item) or _ITEM_CLOSED.search(item)
                        or _ITEM_OPENS_ASIDE.match(item)
                        for item in between + _LIST_OR.split(body))):
        return True
    # A cross-segment reach that ASSERTS is a new positive statement: "..., large pneumothorax
    # present". One that stays bare is a list item: "no A, B" keeps B negated.
    return not _ASSERTION.search(segment)


def _post_negated(clause: str, end: int) -> bool:
    """Does a post-cue negate the term ending at `end` -- about THIS study, and not overturned?"""
    post = clause[end:]
    nxt = _ADVERSATIVE.search(post)
    post_window = post[: nxt.start()] if nxt else post
    if not _POST_NEGATION.search(post_window):
        return False
    if _PRIOR_REFERENCE.search(post_window):
        return False  # "not seen on the PRIOR study" negates the past, not this study
    if nxt and _ASSERTION.search(post[nxt.end():]):
        return False  # "...not seen previously, BUT is now PRESENT" -- overturned downstream
    return True


def _says_gone(clause: str, start: int, end: int) -> bool:
    """Does the whole clause say that the term at [start, end) went away, and nothing else?"""
    before = _GONE_BEFORE.match(clause[:start])
    if not before:
        return False
    # "Resolution of <finding>" has said it already. After any other opening the words must follow.
    return bool((_GONE_WHEN_ONLY if before["resolution"] else _GONE_AFTER).match(clause[end:]))


def _is_asserted(clause: str, start: int, end: int, ends_sentence: bool = True, findings: bool = False) -> bool:
    """Is the term at [start, end) in this clause ASSERTED (present), not negated?

    `_says_gone` reads the WHOLE clause, so it is asked only when the sentence ends with the clause.
    The two readings above look at the words next to the term, and are asked as before."""
    return not (_pre_negated(clause, start, end, findings) or _post_negated(clause, end)
                or (ends_sentence and _says_gone(clause, start, end)))


def find_asserted_terms(text: str, terms: Iterable[str], *, findings: bool = False) -> list[str]:
    """The subset of `terms` that appear ASSERTED (present and not negated) in `text`.

    Returns them in the ORDER `terms` is given (so a caller's flag order is stable), de-duplicated.
    A term counts as asserted if ANY single occurrence of it is asserted -- "no small pneumothorax
    but a large pneumothorax remains" asserts pneumothorax on the second mention. Matching is
    word-boundary and case-insensitive ("mass" never fires on "massive").

    `findings=True` says that the terms name findings. A "no" that is about something else then does not
    reach them: "no midline shift from the HEMORRHAGE" asserts it (see _LINKED). Leave it out for words
    that name none: "no hematoma from the BIOPSY" recommends no biopsy.
    """
    # Newlines collapse to spaces BEFORE clause-splitting: MIMIC-style reports hard-wrap mid-
    # sentence ("Cannot\nrule out aortic dissection"), and treating the wrap as a boundary strands
    # the hedge in the previous clause and turns a live concern into a suppressed indication query.
    low = (text or "").lower().replace("\n", " ")
    if not low.strip():
        return []
    clauses = _split_clauses(low)
    out: list[str] = []
    for term in terms:
        pat = _term_pattern(term)  # singular AND plural forms ("emboli", "pneumothoraces", ...)
        if any(_is_asserted(clause, m.start(), m.end(), ends_sentence, findings)
               for clause, ends_sentence in clauses for m in pat.finditer(clause)):
            out.append(term)
    return out



# --- narrative sectioning for the scanners ------------------------------------------------------
# A production fhir2 `conclusion` carries the full sectioned narrative (INDICATION: / FINDINGS: /
# IMPRESSION: ... -- the same field report-verification's report_body.py parses). The INDICATION /
# HISTORY section names the SUSPICION ("evaluate for pneumothorax", "concern for PE"), which is not
# a finding: scanning it re-flags every normal study and defeats the entire point of #78. The
# COMPARISON section describes the PRIOR study, and TECHNIQUE the acquisition. So the scanners read
# only the result-bearing sections when headers are present -- and the whole text when they are not
# (a bare unstructured conclusion stays fully scanned; absence of headers must not reduce safety).
# Vocabulary mirrors report_body.py's headers; report-verification keeps its own richer parser for
# the PI rules (Golden rule 4 -- this helper exists so the impression agent does not need it).

_SCAN_SECTIONS = frozenset({"findings", "impression", "conclusion", "recommendation", "recommendations"})
# The sections that say why the study was ordered. "REASON FOR EXAM: Evaluate for pneumothorax." is an
# indication under another name, and raised the flag of a normal study while it was unknown (#145).
_WHY_SECTIONS = frozenset({
    "clinical history", "history", "indication", "indications",
    "clinical information", "clinical data", "clinical question",
    *(f"{why} for {the}{study}" for why in ("reason", "indication") for the in ("", "the ", "this ")
      for study in ("exam", "examination", "study"))})
_SKIP_SECTIONS = _WHY_SECTIONS | {"technique", "comparison", "comparisons"}
_ALL_HEADERS = sorted(_SCAN_SECTIONS | _SKIP_SECTIONS, key=len, reverse=True)
# A header's separator is a colon OR a spaced dash ("FINDINGS - Large right pneumothorax").
_HEADER_SEP = r"(?:[ \t]*:|[ \t]+[-–—](?=[ \t]))"
_HEADER_RE = re.compile(r"(?i)\b(" + "|".join(re.escape(h) for h in _ALL_HEADERS) + r")" + _HEADER_SEP)


def _skip_header_counts(text: str, header: re.Match) -> bool:
    """Is this match of a section the scan leaves out (INDICATION, HISTORY, TECHNIQUE, COMPARISON
    and their other names) a header, and not a word in a sentence (#184)?

    In "IMPRESSION: Limited by technique: large left pneumothorax is present." the "technique:"
    is part of the sentence. Read as a header, it opened a skipped section, and the skip took the
    rest of the sentence, finding and all. So one of these counts only where a section can start:
    at the start of the text or of a line, after a full stop or semicolon, or after two or more
    spaces. A report edited in the RIS reaches fhir2 as one line (#131), and that is where its
    paragraph breaks become spaces. A header written in capitals ("COMPARISON:") counts anywhere:
    in a report written in mixed case a sentence does not write the word in capitals, and on a
    one-line report whose spaces were collapsed it is the only mark left. A report written all in
    capitals has no such mark (see the residuals below).

    A match that does not count is scanned, with the words its skip would have left out, unless it
    sits in a sentence that is left out already ("INDICATION: Evaluate, history: pneumothorax
    treated last year."). It still ends the section before it, as it did when every match
    counted. A header alone on its line ("HISTORY:" and a line break) skips the next line whole,
    so on a next line of "Chest pain, limited by technique: portable. Large right pneumothorax."
    this word is where that skip stopped, and the finding after it is scanned. So the scan never
    reads less than it did when every match counted, and a test holds it to that.

    Only these are checked. Since a match that does not count still ends the section before
    it, position only decides whether a section's own words are left out, and only these
    sections are left out.

    KNOWN RESIDUALS (pinned in tests):
      * UNDER-flag, as before #184: in a report written all in capitals every one of these words
        counts, so "IMPRESSION: LIMITED BY TECHNIQUE: LARGE LEFT PNEUMOTHORAX IS PRESENT." still
        loses its finding at "TECHNIQUE:".
      * OVER-flag, new with #184: a header in mixed case after a single space, with no full stop
        before it ("Examination: Chest Indication: evaluate for pneumothorax"), is read as text,
        and the indication is scanned. Before #184 it was left out. The tolerated direction.

    A reader for which reading more is the costly side, one that asks whether the report already
    dealt with something, or which BI-RADS number it gives, passes any_match_is_a_header to
    scannable_text and reads every match as a header, as before #184.
    """
    if header.group(1).isupper():
        return True
    before = text[: header.start()]
    kept = before.rstrip(" \t")
    return not kept or kept[-1] in "\n.;" or len(before) - len(kept) >= 2


# An UNKNOWN header still ends the previous section. Organ/region sub-headers ("CHEST:", "Chest:",
# "LUNGS:") are dictated capitalized at line start; without this, a finding under "Chest:" that
# follows a History: block is swallowed with the history (a reproduced false negative). Unknown-
# headed content is always KEPT -- only the explicitly-known skip sections are dropped.
_SUB_HEADER_RE = re.compile(r"(?m)^[ \t]*([A-Z][A-Za-z /-]{1,30}?)" + _HEADER_SEP)


# A sentence terminator must be FOLLOWED BY WHITESPACE (or end the text). A bare [.;] also
# matches inside a decimal or an abbreviation, and since a skip section commonly carries a
# date ("COMPARISON: CT 1.5.2026 demonstrated a large right pneumothorax, since resolved"),
# clamping at that first dot leaks the rest of the section back into the scan and raises a
# false critical off a resolved prior. Over-flag is the safe direction here, but it is
# avoidable, so avoid it (PI, on !190).
_SENTENCE_END = re.compile(r"[.;](?=\s|$)")

# A line that says the section is empty is a complete statement with or without a full stop:
# "COMPARISON: None" is commonly dictated bare, and read as unfinished it took the next line's
# finding with it, hiding a pneumothorax from the critical scan (#216). Whole-line match only, so
# "None of the prior films" or "No prior CT of the chest was" still read as unfinished.
_NOTHING_TO_SAY = re.compile(
    r"(?i)^\s*(?:none|n/?a|not\s+available|none\s+(?:available|provided|given|listed)|"
    r"no\s+(?:prior|previous|comparison)(?:\s+(?:studies|study|exams?|examinations?|imaging|films?|"
    r"radiographs?))?(?:\s+(?:available|for\s+comparison))?)\s*$")


def _line_ends_sentence(line: str) -> bool:
    """Does `line` finish what it says: a trailing ./; or a whole-line "None" (#216)?"""
    return line.rstrip().endswith((".", ";")) or bool(_NOTHING_TO_SAY.match(line))


def _clamped_skip_end(text: str, body_start: int, hard_end: int) -> int:
    """Where a skipped section's PROVABLE content ends: its header line plus hard-wrap
    continuations.

    A skip section must not swallow everything to the next header: a short report that dictates
    the finding WITHOUT a FINDINGS header, after a trailing INDICATION/COMPARISON/TECHNIQUE line
    ("COMPARISON: None available.\\nLarge right tension pneumothorax..."), would positionally
    attribute the finding to the skip section and delete it -- a reproduced under-flag, the
    failure class this module exists to prevent. So the skip consumes further lines only while
    they are hard-wrap continuations (the previous line did not finish a sentence); a blank line,
    or a new line after a completed sentence, is no longer provably the section's own prose and
    is scanned instead (doubt resolves toward scanning).

    THE SAME RULE APPLIES WITHIN A LINE (#131). A skip section ends at the first sentence
    terminator on its first line, and only falls through to the hard-wrap chain when that line
    finished no sentence. Clamping on the LINE boundary alone was an accident of how the rule
    was first written, and production does not have line boundaries: `strip_html` replaces tags
    with a SPACE and TinyMCE bodies are <p>-delimited, so a report authored or edited in the RIS
    reaches fhir2 as ONE line. With no newline to stop at, the skip ran to the end of the text
    and deleted every finding after it -- the pre-clamp behaviour, reproduced. Seeded narratives
    keep their newlines and were never affected, which is why the cohort looked clean until a
    human touched a study.

    A terminator must be FOLLOWED BY WHITESPACE (or end the text), because a bare [.;] also
    matches inside a decimal or an abbreviation. Without that, "COMPARISON: CT 1.5.2026
    demonstrated a large right pneumothorax, since resolved" clamps at the dot in the date and
    leaks the rest of the section back into the scan, raising a critical off a prior that the
    same sentence says is resolved.

    KNOWN RESIDUALS of the terminal-punctuation proxy (pinned in tests, accepted per the module
    policy -- all are strictly SMALLER errors than the pre-clamp swallow-to-next-header):
      * UNDER-flag: a skip header line that does NOT end a sentence ANYWHERE ("COMPARISON: chest
        CT 2024") consumes the following continuation CHAIN -- every line up to the first one
        that ends in ./; (or a blank line / the next header). A finding dictated there, including
        a hard-wrapped one swallowed whole, is silenced. The pre-clamp behaviour silenced
        everything to the next header; this residual ends at the first completed sentence, and
        since #131 it is smaller again: a first line that completes a sentence never reaches the
        chain at all. Since #216 a line that only says the section is empty ("COMPARISON: None",
        "No prior studies", no full stop) also completes one, so the commonest bare line no
        longer takes the next line's finding with it.
      * OVER-flag: an abbreviation or an ordinal followed by a space ("Dr. Smith", "1. Chest")
        ends the skip early, so the remainder of that section is scanned. Same tolerated
        direction as the residual below, and smaller: it costs a section's tail, not a page.
      * OVER-flag: the second-and-later sentences of a skipped section are scanned, and a finding
        named there flags. Where the next header shows that they are still the section's own, the
        words that only ask for a finding or recall a past one are left out again (#145, see
        _without_requests). What is left of this residual: a request before an IMPRESSION with no
        FINDINGS, and one in other words ("Status post evacuation of a subdural hemorrhage").
    """
    lines = text[body_start:hard_end].split("\n")
    first_end = _SENTENCE_END.search(lines[0])
    end_offset = first_end.end() if first_end else len(lines[0])
    if first_end or _NOTHING_TO_SAY.match(lines[0]):
        return body_start + end_offset
    prev = lines[0]
    for line in lines[1:]:
        if not line.strip() or _line_ends_sentence(prev):
            break
        end_offset += 1 + len(line)
        prev = line
    return body_start + end_offset


# WHAT THE STUDY WAS ORDERED FOR (#145). The skip above ends at the first full stop, so the next
# sentence of a history was read as a finding: "HISTORY: Chest pain. Evaluate for pneumothorax."
# raised the critical flag of a normal chest film, and so did "TECHNIQUE: Portable view. Obtained to
# exclude pneumothorax." and "HISTORY: Dyspnea. Prior pulmonary embolism."
#
# Two things have to hold before such words are left out as well. The next header has to be one that
# findings do not come before (_OWN_TEXT_BEFORE), so that the text is still the section's own. Before
# an IMPRESSION it may be the findings with no header of their own, and all of it is scanned as before.
# And the words have to open, at the start of the sentence or after a comma, as a request or as
# something past, and then name findings and nothing else.
#
# Only the part that is certain is left out: the opening words and the findings they name. The names end
# at the first preposition ("Evaluate for fracture AFTER a fall with hemorrhage" still reads the
# hemorrhage) or at a comma with no and/or after it ("Evaluate for fracture, right pneumothorax" still
# reads the pneumothorax). With a word on how the finding is, or a "no", from there to the end of the
# sentence, nothing is left out: "Evaluate for pneumothorax, which is LARGER", "Prior pneumothorax
# IMPROVED", "Evaluate for CHANGE in the pneumothorax". Nor is a finding the sentence knows is there:
# "KNOWN brain mass", "Evaluate for THE pneumothorax". Nor is a past that is not over: "Prior infarct and
# ACUTE hemorrhage", "History of RECENT pulmonary embolism".
_OWN_TEXT_BEFORE = _SKIP_SECTIONS | {"findings", "examination", "exam", "procedure"}

_ASK = (r"(?:(?:evaluate|assess|eval|check|look|screen)"
        r"(?:\s+(?:the|patient|chest|lungs?|head|brain|neck|spine|abdomen|pelvis)){0,3}\s+for|"
        r"(?:evaluation|assessment)\s+for|looking\s+for|exclude)")
# "Rule out" on its own is a negation cue already and is left to it (see _PRE_NEGATION). After "to" the
# cue is void, since "recommend CTA TO rule out dissection" is a live concern, so here it is a request.
_REQUEST = re.compile(
    rf"(?:please\s+)?{_ASK}\s+|"
    r"(?:(?:the|this|an?|portable|frontal|lateral|upright|expiratory|additional|chest|head|brain|ct|cta|mri?|"
    r"stud(?:y|ies)|exam(?:ination)?|images?|imaging|films?|views?|radiographs?|x-?rays?|scans?|was|were)\s+)*"
    rf"(?:(?:obtained|performed|acquired|done|ordered|requested)\s+)?to\s+(?:{_ASK}|rule\s+out|r/o)\s+", re.I)
_SUSPICION = re.compile(
    r"(?:(?:there\s+is|clinical|high|low|strong|some)\s+)*"
    r"(?:(?:concerns?|suspicion)\s+(?:for|of)|concerned\s+for|question(?:\s+of)?|query|suspected)\s+|\?+\s*", re.I)
_QUESTION = re.compile(r"(?:(?:is|are)\s+there\s+)?", re.I)      # only when a question mark ends the sentence
_PAST = re.compile(
    r"(?:(?:(?:past|prior|previous|remote|distant|medical|surgical|significant)\s+)*history\s+of\s+|h/o\s+|"
    r"(?:prior|previous|remote)\s+)(?:(?:suspected|possible|questionable)\s+)?", re.I)

_NAMED = re.compile(
    r"(?:the\s+)?(?:presence|possibility|evidence|signs?)\s+of\b|such\s+as\b|status\s+post\b|[hrs]/[op]\b|"
    r"[^\W\d_]+(?:['’-][^\W\d_]+)*|\S", re.I)
_NAMED_JOIN = re.compile(r"(?:and|or|vs|versus|including|such\s+as|/)$", re.I)
_NAMED_FIRST = re.compile(                                        # in front of a finding that is asked for
    r"(?:an?|any|new|recurrent|possible|potential|suspected|underlying|.*\sof)$", re.I | re.S)
_PREPOSITION = (
    r"(?:about|after|along|among|around|as|at|because|before|behind|below|beneath|beside|between|by|despite|"
    r"during|following|for|from|given|in|into|near|of|off|on|onto|over|per|post|since|that|through|to|towards?|"
    r"under|until|upon|when|where|which|while|who|whose|with|within)")
_NAMED_END = re.compile(rf"(?:{_PREPOSITION}|rule|status\s+post|[hrs]/[op])$", re.I)
# A word that says how the finding is, that it is known, or "no". Then the sentence says more than what
# was asked. The first pattern counts anywhere from the finding on, the second only among the words that
# name it: "prior pneumothorax REACCUMULATED" says how it is now, "prior pneumothorax TREATED" does not,
# and "prior CT SHOWS hemorrhage" is what a study found (see also _STUDY_WORD).
_SAYS_MORE = re.compile(
    r"\b(?:known|no|not|without|never|nor|has|have|had|be|being|do|does|did|improv\w*|better|worse\w*|"
    r"similar|same|smaller|bigger|less|more|increas\w*|decreas\w*|enlarg\w*|expan\w*|exten\w*|grow\w*|"
    r"spread\w*|recur\w*|evolving|progress\w*|chang\w*|size|sizable|stability|status(?!\s+post)|resolution|"
    r"resolving|follow(?!ing\b)\w*|active|ongoing|current(?:ly)?|today\w*|continu\w*|untreated|still|it|its|"
    r"show(?:s|n|ed|ing)?|reveals?|confirms?|cm|mm|(?<!such\s)as)\b", re.I)
_SAYS_NOW = re.compile(
    r"(?:the|this|these|those|her|his|their|(?!(?:treated|drained|repaired)$)[\w-]+(?<!sid)ed|"
    r"(?!bleeding$)[\w-]+ing|back|came|went|up|found|shrunken|returns?|exists?|causes?|looks?|appears?|"
    r"visible|evident|apparent|obvious|huge|severe|static|constant)$", re.I)
# Only after words that recall a finding. "Evaluate for ACUTE hemorrhage" is still a question.
_NOT_OVER = re.compile(r"(?:acute|recent)(?:ly)?\b", re.I)

_SENTENCE_CUT = re.compile(
    r"[.;](?=\s|$)|(?<=\S)[?!]+(?=\s|$)|\n[ \t]*\n|"
    r"(?<=[a-z,])(?:[ \t]*\n[ \t]*|[ \t]{2,})(?=[A-Z])")          # a new line or paragraph with no full stop
_LINE_BREAK = re.compile(r"\n|[ \t]{2}")
# The next sentence can say how the finding is without naming it: "Prior pneumothorax. NOW LARGER." A word
# on how it is counts only where no other noun follows, so "WORSENING dyspnea" and "ON warfarin" do not.
_STATE = (
    r"(?:present|seen|noted|visible|evident|confirmed|proven|found|persist\w*|remain\w*|unchanged|unresolved|"
    r"stable|static|similar|same|larger|smaller|bigger|worse\w*|better|improv\w*|increas\w*|decreas\w*|"
    r"enlarg\w*|expand\w*|grow\w*|progress\w*|evolving|resolving|recur\w*|reaccumulat\w*|large|small|tiny|"
    r"trace|moderate|massive|huge|extensive|mild|severe|right|left|bilateral|(?:right|left)-sided|apical|basal|"
    r"\d[\d.]*\s*[cm]m)")
_GOES_ON = re.compile(
    r"\s*(?:(?:it|they|which|yes)\b|no\s+(?:\w+\s+)?change|not\s+(?:yet\s+)?(?:resolved|changed|treated|drained)|"
    r"(?:(?:now|still|again|also|today|this|that|these|those|is|are|was|were|has|have|been|appears?|much|\w+ly|"
    rf"on|in|at|the|{_STATE})\s+)*{_STATE}"
    rf"(?=\s*(?:$|[^\w\s-]|(?:today|now|again|than|compared|and|but|{_PREPOSITION})\b)|\s+-))", re.I)


def _named_until(sentence: str, start: int, asked: bool) -> int:
    """Where the findings named from `start` on end, or 0 when the words do not only name them."""
    comma = end = 0
    item: list[str] = []
    for token in _NAMED.finditer(sentence, start):
        raw = token.group()
        word = raw.lower()
        if asked and not item and _NAMED_FIRST.match(word):
            continue
        if _NAMED_END.match(word):
            break
        if word == "," or _NAMED_JOIN.match(word):
            comma = (comma or token.start()) if word == "," else 0    # an and/or keeps the list going
            item = []
            continue
        if (not word[0].isalpha() or word in item                      # one finding named twice: two sentences
                or (raw[0].isupper() and raw[1:].islower() and token.start())    # "... Large": a new sentence
                or (item and _LINE_BREAK.search(sentence, end, token.start()))   # and a new line may be one
                or _ASSERTION.search(word) or _SAYS_MORE.search(word) or _SAYS_NOW.match(word)
                or _STUDY_WORD.search(word) or _ADVERSATIVE.search(word)
                or (not asked and _NOT_OVER.match(word))):
            return 0
        item.append(word)
        end = token.end()
    return (comma or end) if item else 0


def _without_requests(text: str, why: bool) -> str:
    """`text`, a skipped section's own words after its first sentence, without those that only ask for a
    finding or, in a section that says `why` the study was ordered, suspect one or recall a past one."""
    out, at = [], 0
    while at < len(text):
        cut = _SENTENCE_CUT.search(text, at)
        stop, after = (cut.start(), cut.end()) if cut else (len(text), len(text))
        sentence = text[at:stop]
        # The last word that says more. Numbers after the finding ("in 2019") say nothing about it.
        plain = re.sub(r"\d", " ", sentence)
        said = max((m.start() for rx in (_ASSERTION, _SAYS_MORE) for m in rx.finditer(plain)), default=-1)
        kept, done = "", 0
        for part in re.finditer(r"(?:^|,)\s*", sentence):
            start = part.end()
            opening = _REQUEST.match(sentence, start) or (why and _SUSPICION.match(sentence, start))
            if (not opening and why and "?" in text[stop:after] and "," not in sentence[start:]
                    and not _LINE_BREAK.search(sentence, start)):      # the mark may be about the last line only
                opening = _QUESTION.match(sentence, start)
            past = None if opening or not why else _PAST.match(sentence, start)
            found = opening or past
            named = _named_until(sentence, found.end(), asked=bool(opening)) if found else 0
            if named and said < named and not _GOES_ON.match(text, after):
                kept += sentence[done:start]
                done = named
        kept += sentence[done:]
        # A full stop for a sentence that is left out whole, or a "rule out" before it would reach past it.
        out += ["." if done and not re.search(r"\w", kept) else kept, text[stop:after]]
        at = after
    return "".join(out)


def scannable_text(narrative: str, *, any_match_is_a_header: bool = False, keep_requests: bool = False) -> str:
    """The finding-bearing portion of a report narrative, for the critical-term scanners.

    With recognizable section headers: everything EXCEPT the INDICATION / HISTORY / TECHNIQUE /
    COMPARISON sections -- the indication names the SUSPICION, not a finding, and the comparison
    describes the PRIOR study. Unknown headers (organ sub-headers like "CHEST:", or a template's
    per-finding headers like "PNEUMOTHORAX:") both TERMINATE a skipped section and have their
    content kept WITH the header name -- a template header can itself carry the finding
    ("PNEUMOTHORAX: Large, under tension"). A skipped section only spans its own header line and
    hard-wrap continuations (see _clamped_skip_end); anything after that within its span is kept,
    but for the words that only say what the study was ordered for (see _without_requests).
    Only what is provably non-finding text is dropped; every doubt resolves toward scanning (the
    safe direction). Without headers: the text unchanged. Text before the first header is kept
    for the same reason. Sections are joined with a period so one section's clause can never leak
    negation into the next.

    `any_match_is_a_header` reads every match of INDICATION, HISTORY, TECHNIQUE or COMPARISON as a
    header, as before #184, instead of only those that stand where a section can start (see
    _skip_header_counts). It is for the readers that can be silenced by reading more: what the
    report already dealt with, and its BI-RADS number. They read the requests too, as before #145.

    `keep_requests` keeps the words that only say what the study was ordered for. It is for the
    reader that can be silenced by reading less: the one that clears a flag (#140) when the finding
    is named nowhere but in a plain "No pneumothorax."
    """
    text = narrative or ""
    seen_starts: set[int] = set()
    in_sentence: set[int] = set()  # skip-section words that are not headers (#184)
    boundaries: list[tuple[int, int, str, bool]] = []  # (start, body_start, name, known)
    for m in _HEADER_RE.finditer(text):
        name = m.group(1).strip().lower()
        if (name in _SKIP_SECTIONS and not any_match_is_a_header
                and not _skip_header_counts(text, m)):
            in_sentence.add(m.start())
        boundaries.append((m.start(), m.end(), name, True))
        seen_starts.add(m.start())
    for m in _SUB_HEADER_RE.finditer(text):
        if m.start() not in seen_starts and m.start(1) not in seen_starts:
            boundaries.append((m.start(), m.end(), m.group(1).strip().lower(), False))
    boundaries.sort()
    if not boundaries:
        return text
    parts: list[str] = []
    preamble = text[: boundaries[0][0]].strip()
    if preamble:
        parts.append(preamble)
    in_skip = False  # the section before this boundary was left out right up to it
    for i, (start, body_start, name, known) in enumerate(boundaries):
        end = boundaries[i + 1][0] if i + 1 < len(boundaries) else len(text)
        if name in _SKIP_SECTIONS:
            skip_end = _clamped_skip_end(text, body_start, end)
            # Keep what the skip cannot prove is its own (a finding dictated after the section's
            # last line, with no header of its own).
            tail = text[skip_end:end].strip()
            # A word in a sentence ("limited by technique: ...", #184) is scanned with what its
            # skip would leave out, unless that sentence is left out already. It still ends the
            # section before it, as it did when it counted (see _skip_header_counts).
            left_out = start not in in_sentence or in_skip
            if not left_out:
                said = text[start:skip_end].strip()
                if said:
                    parts.append(said)
            in_skip = left_out and not tail
            following = boundaries[i + 1] if i + 1 < len(boundaries) else None
            if (tail and left_out and not (keep_requests or any_match_is_a_header) and following
                    and following[2] in _OWN_TEXT_BEFORE and following[0] not in in_sentence):
                tail = _without_requests(tail, name in _WHY_SECTIONS)
            if tail:
                parts.append(tail)
            continue
        in_skip = False
        # An unknown header's NAME is content ("PNEUMOTHORAX: Large..."); a known structural
        # header's ("FINDINGS:") is not.
        body = (text[start:end] if not known else text[body_start:end]).strip()
        if body:
            parts.append(body)
    return ". ".join(parts)

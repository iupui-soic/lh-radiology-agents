"""Negation window for the deterministic critical-finding scanners (#78).

The whole point of the module is what it must NOT flag (pertinent negatives) without going blind to
what it MUST flag (a real finding). The design bias is conservative -- ambiguous stays asserted --
because these scanners page physicians. These tests pin both directions and the #78 acceptance
cases; the regression blocks below pin every sentence that was REPRODUCED returning a false
result against an earlier cut of this module -- each of those is a real dictation shape.
"""
import pytest

from radagent_common.negation import find_asserted_terms, scannable_text

TERMS = ("pneumothorax", "hemorrhage", "dissection", "embolism", "mass", "effusion")


def asserted(text):
    return find_asserted_terms(text, TERMS)


# --- #78 acceptance cases (the two that must hold) --------------------------------------------
def test_pertinent_negative_list_flags_nothing():
    # "No" governs the whole comma list -> zero criticalFlags, verification PASS.
    assert asserted("No pneumothorax, pleural effusion, or focal consolidation.") == []


def test_a_stated_positive_finding_is_flagged():
    assert asserted("Large right-sided pneumothorax.") == ["pneumothorax"]


# --- the dangerous direction: a real finding must NOT be suppressed ---------------------------
def test_adversative_after_a_negation_re_asserts_the_finding():
    # "no ... but a large pneumothorax" -> the pneumothorax is REAL; the "no" must not reach it.
    assert "pneumothorax" in asserted("No acute cardiopulmonary process, but a large pneumothorax.")


def test_a_negated_finding_and_a_separate_positive_one_in_the_same_report():
    out = asserted("No pneumothorax. There is a large pleural effusion.")
    assert "pneumothorax" not in out
    assert "effusion" in out


def test_second_positive_mention_wins_over_a_first_negated_one():
    assert "pneumothorax" in asserted("No small apical pneumothorax; large basal pneumothorax present.")


def test_positive_across_a_period_is_not_swallowed_by_an_earlier_negation():
    out = asserted("No pneumothorax. Aortic dissection is present.")
    assert out == ["dissection"]


# --- the annoying direction: pertinent negatives must be suppressed ---------------------------
def test_various_negation_cues_suppress():
    assert asserted("No evidence of pneumothorax.") == []
    assert asserted("Negative for pneumothorax.") == []
    assert asserted("Chest is free of pneumothorax.") == []
    assert asserted("No signs of pneumothorax.") == []
    assert asserted("Without pneumothorax or effusion.") == []


def test_post_negation_resolution_suppresses():
    assert asserted("Pneumothorax has resolved.") == []
    assert asserted("Pneumothorax is absent.") == []
    assert asserted("Pneumothorax not identified.") == []


def test_rule_out_indication_does_not_flag():
    # An indication "r/o pneumothorax" is a question, not a finding.
    assert asserted("Indication: rule out pneumothorax.") == []
    assert asserted("r/o dissection") == []


# --- word-boundary safety (unchanged from the old scanners, must still hold) ------------------
def test_mass_does_not_fire_on_massive():
    assert asserted("Massive consolidation without a discrete mass lesion.") == []
    assert asserted("There is a spiculated mass.") == ["mass"]


def test_empty_and_none_text_is_no_flags():
    assert asserted("") == []
    assert find_asserted_terms(None, TERMS) == []


# --- ordering + de-dup contract ---------------------------------------------------------------
def test_returns_terms_in_the_order_given_deduped():
    text = "Pneumothorax and pneumothorax again with a dissection."
    assert asserted(text) == ["pneumothorax", "dissection"]  # order of TERMS, deduped



# --- reproduced-false-result regressions, first sweep: each case returned the wrong answer -----

# "no <change/improvement/doubt> in the <finding>" suppressed a PRESENT, stable finding.
def test_no_change_in_a_finding_asserts_the_finding():
    assert asserted("No significant change in the large pneumothorax.") == ["pneumothorax"]
    assert asserted("No improvement in the pneumothorax.") == ["pneumothorax"]
    assert asserted("No significant interval change in the large right pneumothorax.") == ["pneumothorax"]
    assert "embolism" in asserted("Compared to prior there is no interval change of the known pulmonary embolism")
    assert asserted("There is no longer any doubt about the pneumothorax.") == ["pneumothorax"]


def test_no_directly_governing_the_finding_still_suppresses():
    # The meta-noun guard must not weaken the plain negative: here "no" DOES govern the finding.
    assert asserted("No significant pneumothorax.") == []
    assert asserted("No interval development of pneumothorax.") == []


# A leading "no"/"without" reached across commas and silenced a POSITIVE finding
# appended later in the same sentence.
def test_a_positive_statement_after_a_comma_is_not_swallowed_by_an_earlier_negation():
    assert asserted("No pleural effusion, large pneumothorax present.") == ["pneumothorax"]
    assert asserted("No consolidation, moderate hemorrhage identified.") == ["hemorrhage"]
    assert "pneumothorax" in asserted("Lungs clear without effusion, new large pneumothorax")
    assert "pneumothorax" in asserted("No focal consolidation, effusion stable, large left pneumothorax unchanged")
    assert asserted("No comparison available, pneumothorax is present.") == ["pneumothorax"]
    assert asserted("Without contrast, a large pneumothorax is seen.") == ["pneumothorax"]


def test_the_negated_list_shapes_still_suppress():
    # The comma-scope rule must not weaken the list forms the module exists for.
    assert asserted("No pneumothorax, pleural effusion, or focal consolidation.") == []
    assert asserted("No pneumothorax, pleural effusion, or focal consolidation is seen.") == []
    assert asserted("No pneumothorax is seen.") == []      # cue and term in the same segment


# A post-negation about the PRIOR study suppressed a finding that is present NOW.
def test_prior_study_negation_does_not_suppress_the_current_finding():
    assert asserted("Pneumothorax is not seen on the prior study but is now present.") == ["pneumothorax"]
    assert asserted("Pneumothorax not seen previously, now large.") == ["pneumothorax"]
    assert asserted("Pneumothorax which was excluded on prior CT is now present.") == ["pneumothorax"]
    assert asserted("Pneumothorax was excluded, but is now present.") == ["pneumothorax"]


# "cannot/unable to rule out X" is a live concern that must page -- it was suppressed as if
# it were the indication query form (a paging regression vs the pre-#78 scanners).
def test_hedged_rule_out_asserts():
    assert asserted("Cannot rule out dissection.") == ["dissection"]
    assert "pneumothorax" in asserted("Unable to rule out pneumothorax.")
    assert "dissection" in asserted(
        "Mediastinal widening. Cannot rule out dissection. CT angiography recommended emergently.")


def test_bare_rule_out_still_reads_as_the_indication_query():
    assert asserted("Indication: rule out pneumothorax.") == []
    assert asserted("r/o dissection") == []
    assert asserted("Pneumothorax was ruled out.") == []


def test_to_rule_out_reads_as_an_active_recommendation_and_pages():
    # The bare "to" hedge alternative is deliberate: "recommend CTA TO rule out X" is an active
    # recommendation about a live concern, not the indication query. Pinned so the documented
    # behavior cannot silently regress (remove the `|to` alternative and this fails).
    assert asserted("Recommend CTA to rule out dissection.") == ["dissection"]
    assert "embolism" in asserted("Further imaging advised to rule out pulmonary embolism.")


# The scanners read the INDICATION/HISTORY sections, where the SUSPICION is named.
def test_scannable_text_drops_indication_history_technique_comparison():
    narrative = (
        "INDICATION: Chest pain, evaluate for pneumothorax.\n"
        "TECHNIQUE: PA and lateral.\n"
        "COMPARISON: Prior CXR with small pneumothorax.\n"
        "FINDINGS: Lungs are clear.\n"
        "IMPRESSION: No pneumothorax."
    )
    scoped = scannable_text(narrative)
    assert "evaluate for" not in scoped
    assert "PA and lateral" not in scoped
    assert "Prior CXR" not in scoped
    assert "Lungs are clear" in scoped and "No pneumothorax" in scoped
    assert find_asserted_terms(scoped, TERMS) == []


def test_scannable_text_without_headers_is_the_whole_text():
    # Absence of structure must not reduce safety: a bare narrative stays fully scanned.
    assert scannable_text("Large right-sided pneumothorax.") == "Large right-sided pneumothorax."
    assert scannable_text("") == ""


def test_scannable_text_keeps_the_preamble_before_the_first_header():
    narrative = "Large pneumothorax.\nTECHNIQUE: portable AP."
    assert "Large pneumothorax." in scannable_text(narrative)


def test_finding_dictated_after_a_trailing_skip_header_is_still_scanned():
    """Reproduced under-flag: a short report with skip headers but NO FINDINGS header dictates
    the finding as bare trailing text. Positionally it sits inside the last skip section, and
    dropping it to end-of-text silenced a tension pneumothorax that an unscoped scan flagged --
    the exact failure class this module must never introduce. A skip section owns only its header
    line (plus hard-wrap continuations); a new sentence on a new line is scanned."""
    narrative = (
        "INDICATION: Trauma.\n"
        "COMPARISON: None available.\n"
        "Large right tension pneumothorax with mediastinal shift."
    )
    assert find_asserted_terms(scannable_text(narrative), TERMS) == ["pneumothorax"]

    # Same shape with the skip header in the MIDDLE of the report.
    narrative2 = (
        "FINDINGS: Limited exam.\n"
        "TECHNIQUE: Portable AP.\n"
        "Large right pneumothorax is new."
    )
    assert find_asserted_terms(scannable_text(narrative2), TERMS) == ["pneumothorax"]


def test_hard_wrapped_skip_section_content_stays_skipped():
    """The clamp must not undo the skip's purpose: a MIMIC-style hard-wrapped indication whose
    sentence continues onto the next line is still the indication -- 'concern for pneumothorax'
    is a suspicion, not a finding, wherever the line breaks."""
    narrative = (
        "INDICATION: 55M with chest pain, concern for\n"
        "pneumothorax after fall.\n"
        "FINDINGS: Lungs are clear."
    )
    scoped = scannable_text(narrative)
    assert "concern for" not in scoped and "after fall" not in scoped
    assert find_asserted_terms(scoped, TERMS) == []


# --- reproduced-false-result regressions, second sweep: found against the once-fixed module ----

def test_hedged_rule_out_with_intervening_adverbs_asserts():
    assert asserted("Cannot completely rule out dissection.") == ["dissection"]
    assert "embolism" in asserted("Cannot entirely rule out pulmonary embolism.")
    assert "dissection" in asserted("Unable to definitively rule out dissection.")
    assert "pneumothorax" in asserted("Cannot reliably rule out a small pneumothorax.")
    assert "hemorrhage" in asserted("Difficult to completely rule out hemorrhage.")


def test_existence_presupposing_comparison_nouns_assert():
    assert asserted("No interval enlargement of the known mediastinal mass.") == ["mass"]
    assert "pneumothorax" in asserted("No significant increase in the size of the large pneumothorax.")
    assert asserted("No interval resolution of the pneumothorax.") == ["pneumothorax"]
    assert "effusion" in asserted("No interval decrease in the moderate pleural effusion.")
    assert "dissection" in asserted("No extension of the known type B dissection.")
    assert "mass" in asserted("No appreciable growth of the right renal mass.")
    assert "embolism" in asserted("No interval migration of the known pulmonary embolism.")
    # qualifier window: three qualifiers, and a hyphenated one
    assert "pneumothorax" in asserted("No definite significant interval change in the pneumothorax.")
    assert "pneumothorax" in asserted("No short-term interval change in the large pneumothorax.")


def test_new_finding_appearance_negations_still_suppress():
    # "development"/"evidence" denote APPEARANCE of something new -- these negate the finding.
    assert asserted("No interval development of pneumothorax.") == []
    assert asserted("No evidence of pneumothorax.") == []


# --- a "no" that is about something else: the finding is only its cause or its place -------------------
# "No midline shift from the subdural hemorrhage" denies the shift, not the hemorrhage. All of these read
# as negated, so a report that named the finding only this way raised no flag.
LINK_TERMS = ("dissection", "pneumothorax", "hemorrhage", "occlusion", "rupture", "infarct", "embolism",
              "fracture", "mass")


def _there(sentence):
    return find_asserted_terms(sentence, LINK_TERMS, findings=True)


@pytest.mark.parametrize("sentence, there", [
    ("No midline shift from the subdural hemorrhage.", "hemorrhage"),
    ("No mass effect from the hemorrhage.", "hemorrhage"),
    ("No midline shift, herniation, or mass effect from the subdural hemorrhage.", "hemorrhage"),
    ("No midline shift from the acute on chronic subdural hemorrhage.", "hemorrhage"),
    ("No hydrocephalus from the subdural and subarachnoid hemorrhage.", "hemorrhage"),
    ("No midline shift from the previously seen subdural hemorrhage.", "hemorrhage"),
    ("No underlying mass to explain the hemorrhage.", "hemorrhage"),
    ("No source for the hemorrhage is identified.", "hemorrhage"),
    ("No evidence of right heart strain secondary to the known pulmonary emboli.", "embolism"),
    ("No mediastinal shift due to the large left pneumothorax.", "pneumothorax"),
    ("No mediastinal shift from the right-sided pneumothorax.", "pneumothorax"),
    ("No mediastinal shift in the setting of a moderate right pneumothorax.", "pneumothorax"),
    ("No chest tube is present despite a moderate right pneumothorax.", "pneumothorax"),
    ("No drain has been placed for the large left pneumothorax.", "pneumothorax"),
    ("No pneumothorax associated with the rib fractures.", "fracture"),
    ("No other fracture beyond the known rib fracture.", "fracture"),
    ("No hemorrhage within the infarct.", "infarct"),
    ("No hemorrhagic transformation of the left MCA infarct.", "infarct"),
    ("No infarct distal to the occlusion.", "occlusion"),
    ("Absence of flow beyond the occlusion.", "occlusion"),
    ("No contrast in the false lumen of the dissection.", "dissection"),
    ("No rupture of the known mass.", "mass"),
    ("Without edema around the enhancing mass.", "mass"),
])
def test_a_finding_that_is_only_the_cause_or_the_place_is_there(sentence, there):
    """The finding flags, and what the "no" denies does not."""
    assert _there(sentence) == [there]


@pytest.mark.parametrize("sentence", [
    # "of the" and "for the" after a word that denies the finding itself
    "No evidence of the pneumothorax.",
    "No radiographic evidence of the previously seen pneumothorax.",
    "No sign of the pneumothorax.",
    "No recurrence of the hemorrhage.",
    "No visualization of the fracture.",
    "No evidence for the fracture.",
    # the place where it was looked for, and what does not fit it
    "No abnormality at the site of the mass.",
    "No abnormality in the region of the mass.",
    "No lucency compatible with the fracture.",
    # it is past, gone, or only suspected or felt
    "No abnormality underlying the palpable mass.",
    "No bleeding from the resected mass.",
    "No hemorrhage in the prior infarct.",
    "No finding to explain the suspected embolism.",
    # a rest of it
    "No residual air from the pneumothorax.",
    "No longer any mass effect from the hemorrhage.",
    # other words stand between the linking word and the finding
    "No filling defect in the pulmonary arteries to suggest embolism.",
    "No filling defect in the pulmonary arteries consistent with embolism.",
    "No filling defect in the pulmonary arteries indicating embolism.",
    "No consolidation in the lungs, pneumothorax or mass.",
    "No consolidation in the lungs or mass.",
    "No consolidation in the lungs and mass.",
    # the name goes on after the finding
    "No bleeding from the mass biopsy.",
    "No defect in the pulmonary embolism protocol.",
    "No midline shift from the mass effect.",
    # the finding is what is denied
    "No fracture in the left hip.",
    "No hemorrhage in the posterior fossa.",
])
def test_a_negative_about_the_finding_itself_stays_one(sentence):
    assert _there(sentence) == []


@pytest.mark.parametrize("link", [
    *("from/due to/secondary to/caused by/because of/owing to/attributable to/related to/resulting from/"
      "as a result of/associated with/accompanying/complicating/causing/responsible for/explain/explains/"
      "explaining/account for/accounts for/accounting for/in/within/inside/into/around/surrounding/through/"
      "across/along/near/beside/next to/adjacent to/beneath/underneath/under/underlying/over/overlying/behind/"
      "above/below/beyond/besides/in addition to/distal to/proximal to/despite/in spite of/in the setting of").split("/"),
    *(f"{noun} of" for noun in (
        "expansion propagation spread rupture transformation conversion enhancement angulation healing union "
        "recanalization recanalisation reperfusion complication complications source cause etiology aetiology "
        "lumen").split()),
    *(f"{word} for" for word in (
        "source cause explanation reason etiology aetiology treatment placed needed required").split())])
def test_every_linking_word_is_read(link):
    assert _there(f"No edema {link} the infarct.") == ["infarct"]


@pytest.mark.parametrize("link", ["despite", "in spite of", "in the setting of"])
@pytest.mark.parametrize("word", ["", "a ", "the ", "this ", "large "])
def test_after_some_linking_words_the_article_can_be_missing(link, word):
    assert _there(f"No edema {link} {word}infarct.") == ["infarct"]


@pytest.mark.parametrize("word", ["this", "that", "these", "those", "his", "her", "their", "known"])
def test_a_word_like_the_names_a_finding_that_is_there(word):
    assert _there(f"No edema from {word} infarct.") == ["infarct"]
    assert _there("No edema from infarct.") == []


@pytest.mark.parametrize("word", (
    "prior previous past old remote former earlier resolved healed resected removed excised ablated evacuated drained "
    "treated repaired palpable palpated felt reported alleged suspected questioned queried query possible possibly "
    "probable probably likely potential potentially presumed or nor if as than to of for with without on in at by "
    "from into after before since during post status and no not is are was were has have had be been may might could "
    "can cannot should would will that which who whose when where while suggestive suggesting representing").split())
def test_a_word_that_does_not_describe_the_finding_keeps_the_negative(word):
    assert _there(f"No edema in the brain {word} infarct.") == []


@pytest.mark.parametrize("word", (
    "healing enhancing enlarging obstructing occluding evolving existing underlying expanding cavitating growing "
    "bleeding persisting remaining large small acute left displaced previously").split())
def test_a_word_that_describes_the_finding_does_not(word):
    assert _there(f"No edema from the {word} infarct.") == ["infarct"]


@pytest.mark.parametrize("side", ["subdural", "epidural", "extradural", "intraventricular", "left", "right"])
def test_two_kinds_of_one_finding_are_read_together(side):
    assert _there(f"No midline shift from the large and {side} hemorrhage.") == ["hemorrhage"]


@pytest.mark.parametrize("word", "residual residua remaining remnant remnants sequela sequelae longer".split())
def test_a_rest_of_the_finding_keeps_the_negative(word):
    assert _there(f"No {word} edema from the infarct.") == []


@pytest.mark.parametrize("word", (
    "and or nor but is are was were has have had seen identified noted present demonstrated visualized appreciated "
    "evident detected observed found described on in at of with within from to into since after as by which that "
    "itself today now again currently there above below near along over under between for during while when where "
    "however measuring involving extending").split())
def test_the_name_of_the_finding_ends_before_such_a_word(word):
    assert _there(f"No edema from the infarct {word} the left.") == ["infarct"]
    assert _there(f"No edema from the infarct protocol {word} the left.") == []


def test_at_most_five_words_describe_the_finding():
    assert _there("No edema from the very large acute left frontal infarct.") == ["infarct"]
    assert _there("No edema from the very large acute left inferior frontal infarct.") == []


@pytest.mark.parametrize("sentence", ["No midline shift from the hemorrhage.", "No chest tube despite a pneumothorax."])
def test_only_a_reader_of_findings_gets_this_reading(sentence):
    """The left/right and the follow-up check look for words that name no finding."""
    assert _there(sentence) != []
    assert find_asserted_terms(sentence, LINK_TERMS) == []


@pytest.mark.parametrize("words", ["from the ", "in the infarct ", "edema from the large ", "due to the known "])
def test_a_negative_that_repeats_its_linking_words_is_read_quickly(words):
    import time

    began = time.perf_counter()
    _there("No " + words * 1500 + "infarct.")
    assert time.perf_counter() - began < 5


def test_hedged_concern_after_a_comma_asserts():
    assert asserted("No acute fracture, findings concerning for pulmonary embolism.") == ["embolism"]
    assert "mass" in asserted("No pneumothorax, suspicious mass in the right upper lobe.")
    assert "embolism" in asserted("No consolidation, findings compatible with pulmonary embolism.")
    assert "dissection" in asserted("No fracture, findings worrisome for aortic dissection.")
    assert asserted("Negative for dissection, positive for pulmonary embolism.") == ["embolism"]
    assert "pneumothorax" in asserted("No consolidation, probable small pneumothorax.")
    assert "hemorrhage" in asserted("No effusion, likely small hemorrhage in the right frontal lobe.")


@pytest.mark.parametrize("sentence, expected", [
    ("No pleural effusion, possible pneumothorax.", ["pneumothorax"]),
    ("No effusion, pneumothorax cannot be excluded.", ["pneumothorax"]),
    ("No effusion, pneumothorax cannot be ruled out.", ["pneumothorax"]),
    ("No focal consolidation, pneumothorax not excluded.", ["pneumothorax"]),
    ("No effusion, cannot exclude pneumothorax.", ["pneumothorax"]),
    ("No effusion, concern for pneumothorax.", ["pneumothorax"]),
    ("No effusion, questionable pneumothorax at the left apex.", ["pneumothorax"]),
    ("No consolidation, suspected pneumothorax.", ["pneumothorax"]),
    ("No effusion, equivocal pneumothorax.", ["pneumothorax"]),
    ("No consolidation, findings may represent pneumothorax.", ["pneumothorax"]),
    ("No acute fracture, possible intracranial hemorrhage.", ["hemorrhage"]),
    ("No midline shift, hemorrhage cannot be excluded.", ["hemorrhage"]),
    ("No effusion, unable to exclude pneumothorax.", ["pneumothorax"]),
    ("No effusion, difficult to exclude pneumothorax.", ["pneumothorax"]),
    ("No effusion, pneumothorax not completely excluded.", ["pneumothorax"]),
    ("No effusion, atelectasis versus pneumothorax.", ["pneumothorax"]),
    ("No effusion, differential includes pneumothorax.", ["pneumothorax"]),
])
def test_a_hedged_finding_after_a_negative_asserts(sentence, expected):
    """A hedge is doubt, not a negation. With no size or presence word, the hedged finding after
    the negative read as a bare list item, and a pneumothorax the radiologist could not exclude
    raised no flag. The same hedge in a sentence of its own always flagged."""
    assert asserted(sentence) == expected


def test_a_hedge_word_does_not_undo_the_negative_it_sits_under():
    """The hedge words count only past the negative's own segment, and a resolved or excluded
    finding stays negated."""
    assert asserted("No possible pneumothorax.") == []
    assert asserted("No concern for pneumothorax.") == []
    assert asserted("No subtle pneumothorax.") == []
    assert asserted("No effusion, pneumothorax has resolved.") == []
    assert asserted("No effusion, pneumothorax has been excluded.") == []
    assert asserted("No pneumothorax, atelectasis versus scarring at the left base.") == []
    assert asserted("No pleural effusion or pneumothorax. Possible atelectasis.") == []


@pytest.mark.parametrize("hedge", ["probably", "presumably", "presumed", "perhaps", "maybe", "apparent",
                                   "apparently", "potential", "potentially", "favor", "favoring"])
def test_a_finding_after_a_negative_asserts_whatever_the_hedge_word(hedge):
    """#224: these hedge words were missing, so "No pleural effusion, probably pneumothorax." read
    as one more item of the negated list and raised no flag."""
    assert asserted(f"No pleural effusion, {hedge} pneumothorax.") == ["pneumothorax"]


def test_a_favored_or_probable_finding_after_a_negative_asserts():
    assert asserted("No pleural effusion, pneumothorax favored.") == ["pneumothorax"]
    assert asserted("No midline shift, probably hemorrhage.") == ["hemorrhage"]


def test_the_new_hedge_words_leave_a_plain_negative_alone():
    """#224: a plain list still raises nothing, and neither does "apparent" under its own negative
    or at the end of a segment, where it closes a negated list."""
    assert asserted("No pleural effusion, pneumothorax.") == []
    assert asserted("No pleural effusion, pneumothorax, or consolidation.") == []
    assert asserted("No apparent pneumothorax.") == []
    assert asserted("No consolidation, effusion or pneumothorax apparent.") == []
    assert asserted("No consolidation, pneumothorax apparent.") == []


def test_apparent_with_words_after_it_is_a_known_over_flag():
    """"Apparent" closes a negated list only at the end of its segment. With words after it, it reads
    as a hedge, and the last two items are flagged. That is how "is seen" with words after it reads."""
    assert asserted("No consolidation, effusion or pneumothorax apparent on this exam.") == ["pneumothorax", "effusion"]
    assert asserted("No consolidation, effusion or pneumothorax is seen on this exam.") == ["pneumothorax", "effusion"]


def test_sized_or_measured_finding_after_a_comma_asserts():
    # Nobody writes a size on a finding they are negating.
    assert asserted("No pleural effusion, 2 cm right apical pneumothorax.") == ["pneumothorax"]
    assert "effusion" in asserted("No pneumothorax, small left pleural effusion.")
    assert "effusion" in asserted("No pneumothorax, moderate right pleural effusion.")
    assert "pneumothorax" in asserted("No effusion, trace pneumothorax at the apex.")


def test_and_plus_full_statement_after_a_comma_asserts():
    assert asserted("No effusion, and a large pneumothorax is present.") == ["pneumothorax"]
    assert "effusion" in asserted("No pneumothorax, and there is a moderate left pleural effusion.")
    # but a bare and-tail is still a negated list
    assert asserted("No pneumothorax, effusion, and consolidation.") == []


def test_post_negation_does_not_jump_the_comma_into_the_next_noun_phrase():
    out = asserted("Large left pneumothorax, resolved right pleural effusion.")
    assert "pneumothorax" in out  # the "resolved" belongs to the NEXT finding, not this one


def test_persistent_and_redemonstrated_count_as_assertions():
    assert asserted("No new consolidation, persistent left pleural effusion.") == ["effusion"]
    assert "effusion" in asserted("No pneumothorax, persistent moderate effusion.")
    assert "mass" in asserted("No effusion, redemonstration of the known right hilar mass.")


def test_dash_joined_positive_after_a_negative_asserts():
    assert asserted("No acute fracture -- large pneumothorax present.") == ["pneumothorax"]
    assert asserted("No fracture - large pneumothorax present.") == ["pneumothorax"]
    # unspaced hyphens are not boundaries: ranges and compounds stay intact
    assert asserted("No fracture of T10-T12.") == []


def test_not_seen_to_verb_negates_the_growth_not_the_finding():
    assert asserted("The pneumothorax is not seen to have enlarged.") == ["pneumothorax"]
    assert "pneumothorax" in asserted("Pneumothorax is not seen to extend to the base.")
    assert asserted("Pneumothorax is not seen.") == []  # the plain absence form still suppresses


def test_unknown_caps_subheader_terminates_a_skip_section():
    narrative = ("HISTORY: Fall from ladder.\n"
                 "CHEST: Large right pneumothorax with mediastinal shift.\n"
                 "IMPRESSION: See above.")
    scoped = scannable_text(narrative)
    assert "Fall from ladder" not in scoped
    assert "Large right pneumothorax" in scoped
    assert find_asserted_terms(scoped, TERMS) == ["pneumothorax"]


# --- reproduced-false-result regressions, third sweep -------------------------------------------

def test_plural_and_quantified_findings_match():
    assert asserted("Bilateral pulmonary emboli are present.") == ["embolism"]
    assert asserted("Multifocal intraparenchymal hemorrhages.") == ["hemorrhage"]
    assert asserted("Bilateral pneumothoraces.") == ["pneumothorax"]
    assert "mass" in asserted("Multiple bilateral pulmonary masses, concerning for metastatic disease.")
    assert asserted("Bilateral pleural effusions.") == ["effusion"]
    # and the negated plural still suppresses
    assert asserted("No pleural effusions or pneumothoraces.") == []


def test_exceptive_connectors_assert_the_exception():
    assert asserted("No acute intracranial abnormality with the exception of a small subdural hemorrhage.") == ["hemorrhage"]
    assert asserted("No acute osseous abnormality other than a small right apical pneumothorax.") == ["pneumothorax"]
    assert asserted("No acute abnormality apart from a moderate left pleural effusion.") == ["effusion"]


def test_a_parenthetical_negation_does_not_govern_the_main_finding():
    assert asserted(
        "Portable chest radiograph (no previous imaging available) demonstrates a large right tension pneumothorax."
    ) == ["pneumothorax"]
    out = asserted("Large right pneumothorax (no prior imaging) and a moderate left pleural effusion.")
    assert "pneumothorax" in out and "effusion" in out
    # a negation WITH its term inside the parenthetical still suppresses
    assert asserted("Lungs clear (no pneumothorax).") == []


def test_commaless_and_statement_is_re_anchored():
    assert asserted("No pleural effusion and a large right pneumothorax is present.") == ["pneumothorax"]
    assert "embolism" in asserted(
        "The aorta is intact without evidence of dissection and there is a large central pulmonary embolism.")
    # a bare and-list stays negated
    assert asserted("No pneumothorax and effusion.") == []


def test_hard_line_wrap_does_not_break_a_hedge():
    assert "dissection" in asserted("Mediastinal widening. Cannot\nrule out aortic dissection.")


def test_colon_bounds_negation_scope():
    assert "embolism" in asserted("CTA negative for dissection: incidental pulmonary embolism in the right lower lobe.")


def test_hedge_survives_intervening_punctuation():
    assert asserted("Cannot, however, rule out dissection.") == ["dissection"]


def test_unspaced_double_dash_is_a_boundary():
    assert asserted("No acute fracture--large pneumothorax present.") == ["pneumothorax"]
    assert asserted("No fracture of T10-T12.") == []  # single unspaced hyphen still is not


def test_wider_meta_noun_window_and_reduction():
    assert asserted("No significant short term interval change in the large pneumothorax.") == ["pneumothorax"]
    assert asserted("No interval reduction in the moderate pleural effusion.") == ["effusion"]


def test_template_header_carrying_the_finding_is_kept():
    narrative = ("FINDINGS:\nPNEUMOTHORAX: Large, under tension, with mediastinal shift.\nEFFUSION: None.")
    scoped = scannable_text(narrative)
    assert "pneumothorax" in scoped.lower()
    hits = find_asserted_terms(scoped, TERMS)
    assert "pneumothorax" in hits  # the finding named BY the template header must be seen
    # Known residual (tolerated direction): "EFFUSION: None." over-flags because the colon bounds
    # scope, so the "None" cannot reach back across it. An over-flag a human dismisses; the
    # under-flag above is the failure class that matters.


def test_title_case_subheader_terminates_a_skip_section():
    narrative = ("History: Fall from ladder.\nChest: Large right pneumothorax.\nImpression: See above.")
    scoped = scannable_text(narrative)
    assert "Fall from ladder" not in scoped
    assert find_asserted_terms(scoped, TERMS) == ["pneumothorax"]


def test_dash_style_header_is_recognized():
    narrative = "INDICATION: Trauma.\nFINDINGS - Large right pneumothorax."
    scoped = scannable_text(narrative)
    assert "Trauma" not in scoped
    assert find_asserted_terms(scoped, TERMS) == ["pneumothorax"]


# --- a realistic normal MIMIC-style CXR report is fully silent --------------------------------
def test_a_realistic_normal_cxr_report_flags_nothing():
    report = (
        "FINDINGS: The lungs are clear without focal consolidation, pleural effusion, or "
        "pneumothorax. The cardiomediastinal silhouette is normal. No acute osseous abnormality.\n"
        "IMPRESSION: No acute cardiopulmonary process. No pneumothorax."
    )
    assert asserted(report) == []


def test_a_realistic_positive_cxr_report_flags_the_finding():
    report = (
        "FINDINGS: There is a large right-sided pneumothorax with mediastinal shift.\n"
        "IMPRESSION: Large tension pneumothorax; recommend immediate decompression."
    )
    assert "pneumothorax" in asserted(report)


# --- KNOWN RESIDUALS of the skip-clamp's terminal-punctuation proxy -------------------
# These two tests pin CURRENT behaviour, not desired behaviour (module policy: "fix if
# mechanical, otherwise document"). Both are strictly smaller errors than the pre-clamp
# swallow-to-next-header. If either assertion starts failing, the heuristic changed --
# re-decide the trade-off deliberately, don't just flip the assert.

def test_residual_a_skip_header_that_ends_no_sentence_swallows_the_continuation_chain():
    """UNDER-flag residual: "COMPARISON: chest CT 2024" has no terminal ./; so following lines
    read as hard-wrap continuations of the skip section until one completes a sentence -- a
    finding dictated there is silenced, and a HARD-WRAPPED finding is swallowed whole, both
    lines (the pre-#78-fix behaviour silenced to end-of-text; this ends at the first ./;).
    A bare line that only says the section is empty is no longer part of this residual (#216):
    see test_a_bare_none_line_ends_a_skip_section."""
    report = ("FINDINGS: Lungs clear.\n"
              "COMPARISON: chest CT 2024\n"
              "Large right pneumothorax is new.")
    assert "pneumothorax" not in scannable_text(report).lower()  # documented residual
    wrapped = ("FINDINGS: Lungs clear.\n"
               "COMPARISON: chest CT 2024\n"
               "Large right tension\n"
               "pneumothorax is new.")
    assert scannable_text(wrapped).strip() == "Lungs clear."     # the whole chain, not one line


def test_residual_later_sentences_of_a_skip_section_before_an_impression_leak_and_flag():
    """OVER-flag residual (the tolerated direction, but a REAL false page): line 2 of a
    TECHNIQUE paragraph whose line 1 ends in "." is scanned, and a rule-out phrase there
    ASSERTS -- "to exclude" is not a negation cue and the hedge rule voids suppression rather
    than adding it. Before FINDINGS the request is left out since #145 (see below). With no FINDINGS
    header, the text before the IMPRESSION can be the findings, and the leak stays."""
    report = ("TECHNIQUE: Portable AP radiograph.\n"
              "Obtained to exclude pneumothorax.\n"
              "IMPRESSION: Lungs clear.")
    leaked = scannable_text(report)
    assert "exclude pneumothorax" in leaked.lower()           # the leak, pinned
    assert find_asserted_terms(leaked, ["pneumothorax"]) == [
        "pneumothorax"]                                       # ...and it FLAGS (plain terms,
    # exactly how both scanners call this function -- a regex passed as a term is re.escape()d
    # and can never match, which is how the first cut of this pin managed to assert nothing)


# --- #131: a narrative with no line breaks defeated the skip clamp ---------

def test_a_skip_section_stops_at_its_first_sentence_even_with_no_line_breaks():
    """#131. _clamped_skip_end consumed lines[0] whole, so a narrative with NO newline had
    nothing to stop at and the skip swallowed to the next header -- the pre-clamp behaviour
    this function exists to prevent. The RIS path produces exactly that shape: TinyMCE bodies
    are <p>-delimited, and strip_html replaces tags with a SPACE, so a signed report reaches
    fhir2 as one line."""
    one_line = ("FINDINGS: Interval change. IMPRESSION: Limited by technique: portable AP film. "
                "Large left pneumothorax is present.")
    assert "pneumothorax" in scannable_text(one_line)


def test_the_multi_line_path_still_drops_a_hard_wrapped_skip_section():
    """The clamp's original job, unchanged: a skip header line that does not finish a sentence
    still consumes its hard-wrap continuation."""
    wrapped = ("COMPARISON: chest CT dated\n2024 with no acute finding\n"
               "FINDINGS: Large left pneumothorax is present.")
    out = scannable_text(wrapped)
    assert "pneumothorax" in out, "the FINDINGS section must still be scanned"
    assert "2024 with no acute finding" not in out, "the continuation is still the skip's prose"


def test_a_genuine_indication_is_still_dropped_on_one_line():
    """The safe direction must not invert: the indication names the SUSPICION, not a finding,
    and re-flagged every normal study before it was skipped (#78)."""
    normal = ("INDICATION: Rule out pneumothorax after line placement. "
              "FINDINGS: Lungs clear. IMPRESSION: No acute cardiopulmonary process.")
    out = scannable_text(normal)
    assert "Rule out pneumothorax" not in out, "the indication must stay dropped"


def test_a_semicolon_ends_a_skip_clause_the_same_as_a_full_stop():
    """The multi-line clamp has always treated "." and ";" alike; the single-line clamp must
    agree, or the same dictation is scanned or dropped depending on its punctuation."""
    one_line = ("COMPARISON: none available; Large left pneumothorax is present. "
                "IMPRESSION: See findings.")
    assert "pneumothorax" in scannable_text(one_line)


def test_a_completed_sentence_stops_the_skip_before_its_wrap_chain():
    """The first line may CONTAIN a sentence end without ENDING on one. The clamp stops at that
    sentence; it must not then go on consuming hard-wrap continuations, or the finding sitting
    on the next line is swallowed by a section that already finished."""
    wrapped = ("TECHNIQUE: portable AP film. Large left pneumothorax\n"
               "is present and under tension\n"
               "IMPRESSION: See findings.")
    out = scannable_text(wrapped)
    assert "pneumothorax" in out, "the skip ended at its first sentence; the rest is scanned"


def test_a_date_inside_a_skip_section_does_not_end_it():
    """The single-line clamp must not fire on a dot that ends no sentence. A skip section
    routinely carries a date, and clamping inside "1.5.2026" leaks the remainder of the section
    back into the scan -- raising a critical off a prior that the same sentence says is
    resolved. Over-flag is the safe direction for this module, but this one is avoidable."""
    dated = ("FINDINGS: Lungs clear.\n"
             "COMPARISON: CT 1.5.2026 demonstrated a large right pneumothorax, since resolved.\n"
             "IMPRESSION: Normal chest.")
    out = scannable_text(dated)
    assert "pneumothorax" not in out, "the comparison section must stay dropped whole"
    assert "Normal chest" in out, "the impression must still be scanned"


def test_the_abbreviation_over_flag_residual_is_what_the_docstring_says():
    """#131. `_clamped_skip_end`'s docstring calls these residuals "pinned in tests", so pin
    this one. An abbreviation or ordinal followed by a space ends the skip early and the rest
    of the section is scanned. Tolerated per the module policy (doubt resolves toward scanning)
    and strictly smaller than the pre-clamp swallow, but it is a real leak, so it is recorded
    here rather than left to be rediscovered."""
    out = scannable_text("HISTORY: Referred by Dr. Smith for pneumothorax follow up.\n"
                         "FINDINGS: Clear.")
    assert "pneumothorax" in out, "the residual is real: the history tail leaks into the scan"


def test_a_decimal_does_not_end_a_skip_section():
    """The other side of the same rule, and the reason the terminator requires trailing
    whitespace. A date inside a skipped section must not clamp it, or the section's remainder
    raises a critical off a prior the same sentence calls resolved."""
    out = scannable_text("COMPARISON: CT 1.5.2026 demonstrated a large right pneumothorax, "
                         "since resolved.\nFINDINGS: Clear.")
    assert "pneumothorax" not in out, "the comparison section must stay dropped whole"


# --- #184: a finding after a negated clause, and a section word inside a sentence -------------
# The issue's own sentences, with its vocabulary.
TERMS_184 = ("pneumothorax", "effusion", "consolidation")


def test_a_finding_that_follows_a_negated_clause_is_asserted():
    """#184 case 1. A segment between the cue and the term that asserts ends the cue's reach.
    In the first sentence the "and" leaves a bare "left pneumothorax" as the term's own segment;
    in the second the segment before the term's says "is noted"."""
    assert find_asserted_terms("No pleural effusion, large right and left pneumothorax.",
                               TERMS_184) == ["pneumothorax"]
    assert find_asserted_terms("No consolidation, large right effusion is noted, and pneumothorax.",
                               TERMS_184) == ["pneumothorax", "effusion"]


def test_the_184_controls_read_as_before():
    assert find_asserted_terms("No pleural effusion. Large right and left pneumothorax.",
                               TERMS_184) == ["pneumothorax"]
    assert find_asserted_terms("No pleural effusion or pneumothorax.", TERMS_184) == []
    assert find_asserted_terms("No effusion, consolidation, and pneumothorax.", TERMS_184) == []


def test_an_or_after_an_asserting_segment_still_continues_the_negated_list():
    """The new rule does not reach a term whose own segment starts with or/nor: the pneumothorax
    is still one of the things the sentence says are absent. The effusion is flagged, as before,
    because the module reads a size word as an assertion."""
    assert find_asserted_terms("No focal consolidation, large pleural effusion, or pneumothorax.",
                               TERMS_184) == ["effusion"]


@pytest.mark.parametrize("impression", [
    "IMPRESSION: Limited by technique: large left pneumothorax is present.",
    "IMPRESSION: No prior comparison - large right tension pneumothorax.",
    "IMPRESSION: Limited by technique: portable, no prior comparison - large right pneumothorax.",
])
def test_a_section_word_inside_a_sentence_is_not_a_header(impression):
    """#184 case 2. Read as a header, the word opened a skipped section, and the skip took the rest
    of the sentence, pneumothorax and all."""
    scoped = scannable_text(impression)
    assert "pneumothorax" in scoped
    assert find_asserted_terms(scoped, TERMS_184) == ["pneumothorax"]


@pytest.mark.parametrize("narrative", [
    "comparison: prior study with a large pneumothorax\nFINDINGS: No acute process",   # text start
    "FINDINGS: No acute process\ncomparison: prior study with a large pneumothorax",   # line start
    "FINDINGS: No acute process. comparison: prior study with a large pneumothorax",   # full stop
    "FINDINGS: No acute process; comparison: prior study with a large pneumothorax",   # semicolon
    "FINDINGS: No acute process  comparison: prior study with a large pneumothorax",   # 2 spaces
    "FINDINGS: No acute process COMPARISON: prior study with a large pneumothorax",    # capitals
])
def test_a_real_header_is_still_stripped(narrative):
    """Where a section can start, the same word is a header and its section is left out: at the
    start of the text or of a line, after a full stop or semicolon, after two spaces (a paragraph
    break in a report the RIS flattened to one line, #131), or anywhere when written in capitals."""
    scoped = scannable_text(narrative)
    assert "No acute process" in scoped and "pneumothorax" not in scoped


def test_a_findings_header_still_counts_anywhere():
    """Only the headers of the sections the scan leaves out are checked for position. A Findings
    header after a COMPARISON line with no full stop, on one line and after a single space, still
    ends the comparison; otherwise the comparison's skip would take the finding."""
    scoped = scannable_text("COMPARISON: None Findings: Large right pneumothorax.")
    assert find_asserted_terms(scoped, TERMS_184) == ["pneumothorax"]


def test_the_mixed_case_one_space_header_residual_is_what_the_docstring_says():
    """_skip_header_counts names this residual, so it is pinned here. A mixed-case header after a
    single space, with no full stop before it, reads as text, and its indication is scanned. An
    over-flag, the tolerated direction."""
    out = scannable_text("Examination: Chest Indication: evaluate for pneumothorax "
                         "Findings: No pneumothorax.")
    assert "evaluate for pneumothorax" in out, "the residual is real: the indication is scanned"


@pytest.mark.parametrize("narrative", [
    "HISTORY:\nChest pain, limited by technique: portable. Large right pneumothorax.",
    "INDICATION:\nDyspnea, no prior comparison - none. Large right pneumothorax.",
])
def test_a_section_word_on_a_skipped_line_still_ends_that_skip(narrative):
    """A header alone on its line skips the next line whole. The section word inside that line was
    where the skip stopped while it counted as a header, and it still is, so the finding after it
    stays in the scan. A word that ended nothing would let the skip take the pneumothorax."""
    assert find_asserted_terms(scannable_text(narrative), TERMS_184) == ["pneumothorax"]


def test_the_scan_never_reads_less_than_when_every_header_counted(monkeypatch):
    """The #184 position rule may only add text to the scan. Every made-up report is scanned twice:
    with the rule, and with every section word counted as a header, as before #184. The first must
    keep every word of the second, in order, and assert every term the second asserts. The
    second is also what any_match_is_a_header gives, for the readers that keep that reading."""
    import random
    import re

    import radagent_common.negation as negation

    pieces = ["INDICATION:", "Indication:", "indication:", "HISTORY:", "History -", "technique:",
              "Technique:", "TECHNIQUE:", "COMPARISON:", "Comparison:", "comparison -", "FINDINGS:",
              "Findings:", "IMPRESSION:", "CHEST:", "Limited by", "No prior", "no effusion",
              "large right pneumothorax", "new consolidation", "or pneumothorax", "is noted",
              "seen on 1.5.2026", ".", ".", ";", ",", "\n", "\n", "  ", "-"]
    rng = random.Random(184)
    reports = [" ".join(rng.choice(pieces) for _ in range(rng.randint(3, 14))) for _ in range(5000)]
    with_rule = [scannable_text(r) for r in reports]
    as_before = [scannable_text(r, any_match_is_a_header=True) for r in reports]
    monkeypatch.setattr(negation, "_skip_header_counts", lambda text, header: True)
    every_counted = [scannable_text(r) for r in reports]
    assert as_before == every_counted

    def words(text):
        return re.findall(r"[a-z0-9]+", text.lower())

    def in_order(small, big):
        rest = iter(big)
        return all(w in rest for w in small)

    for report, now, before in zip(reports, with_rule, every_counted):
        assert in_order(words(before), words(now)), report
        assert set(find_asserted_terms(before, TERMS_184)) <= set(find_asserted_terms(now, TERMS_184)), report


@pytest.mark.parametrize("narrative", [
    "INDICATION: Evaluate, history: pneumothorax treated last year.",
    "COMPARISON: Chest radiograph from the outside history - large right pneumothorax, resolved.",
])
def test_a_section_word_inside_a_left_out_sentence_is_left_out_with_it(narrative):
    """The word is not a header, but the sentence it sits in belongs to a section the scan leaves
    out, so its words are left out with it. Scanning them would read the indication's question or
    the prior film as this film's finding."""
    assert find_asserted_terms(scannable_text(narrative), TERMS_184) == []


@pytest.mark.parametrize("report", [
    "COMPARISON: None.\nIMPRESSION: Limited by technique: large left pneumothorax is present.",
    "TECHNIQUE: Portable AP.\nIMPRESSION: No prior comparison - large right pneumothorax.",
])
def test_a_section_word_inside_a_sentence_after_a_left_out_section(report):
    """The usual shape of a report: a section the scan leaves out, then the impression. The
    impression is read, so the section before it has ended, and the word in its sentence is read
    as text."""
    assert find_asserted_terms(scannable_text(report), TERMS_184) == ["pneumothorax"]


def test_a_section_word_after_the_kept_end_of_a_left_out_section_is_read():
    """The scan keeps what follows a left-out section's first sentence (a finding dictated after
    it). A section word inside that kept text sits in a sentence that is read, so its words are
    read too."""
    report = "HISTORY: Chest pain.\nLarge right effusion, limited by technique: large left pneumothorax."
    assert find_asserted_terms(scannable_text(report), TERMS_184) == ["pneumothorax", "effusion"]


def test_the_issues_case_3_conclusion_keeps_its_finding():
    conclusion = ("FINDINGS: No pneumothorax.\n"
                  "IMPRESSION: No prior comparison - large right pneumothorax is present.")
    assert find_asserted_terms(scannable_text(conclusion), TERMS_184) == ["pneumothorax"]


def test_the_all_capitals_residual_is_what_the_docstring_says():
    """_skip_header_counts names this residual, so it is pinned here. In capitals the word counts
    anywhere, so a report written all in capitals still loses the finding after it, as before
    #184. An under-flag."""
    out = scannable_text("IMPRESSION: LIMITED BY TECHNIQUE: LARGE LEFT PNEUMOTHORAX IS PRESENT.")
    assert "PNEUMOTHORAX" not in out, "the residual is real: the finding after TECHNIQUE: is cut"


@pytest.mark.parametrize("impression, before_184", [
    ("IMPRESSION: Limited by technique: large left pneumothorax is present.", "Limited by"),
    ("IMPRESSION: No prior comparison - large right tension pneumothorax.", "No prior"),
])
def test_any_match_is_a_header_reads_as_before_184(impression, before_184):
    """The issue's own outputs from before #184, for the readers that keep that reading."""
    assert scannable_text(impression, any_match_is_a_header=True) == before_184


@pytest.mark.parametrize("narrative", [
    "COMPARISON: None\nLarge right pneumothorax.",
    "COMPARISON:\nNone\nLarge right pneumothorax.",
    "COMPARISON: None available\nLarge right pneumothorax.",
    "COMPARISON: No prior studies\nLarge right pneumothorax.",
    "COMPARISON: No previous imaging for comparison\nLarge right pneumothorax.",
    "INDICATION: N/A\nLarge right pneumothorax.",
])
def test_a_bare_none_line_ends_a_skip_section(narrative):
    """#216. A skipped section's line that only says it is empty finishes what it says, full stop
    or not. Read as unfinished, "COMPARISON: None" took the next line for its continuation, and
    the critical scan never saw the pneumothorax on it."""
    assert scannable_text(narrative) == "Large right pneumothorax."
    assert find_asserted_terms(scannable_text(narrative), TERMS) == ["pneumothorax"]


@pytest.mark.parametrize("narrative", [
    "COMPARISON: None of the prior\nfilms show a pneumothorax.",
    "COMPARISON: No prior CT of the\nchest with pneumothorax.",
])
def test_a_line_that_only_starts_with_none_still_wraps(narrative):
    """The "None" line must be the whole line: a sentence that starts with it and wraps is still
    the skipped section's own text."""
    assert "pneumothorax" not in scannable_text(narrative).lower()


# What !304 showed (#216). A hard-wrapped empty-section phrase ("COMPARISON: No prior" then
# "studies with pneumothorax available.") would ideally be skipped, but every rule that skips it
# had to let free text sit between the phrase's noun and its closing word, and real findings
# dictated on that line were hidden with it. The wrap stays scanned. These tests pin that
# leftover and keep the lines that the attempted rules got wrong.


def test_a_wrapped_no_prior_phrase_is_scanned_as_an_accepted_over_flag():
    """Known leftover of #216, in the tolerated direction: the comparison's own pneumothorax is
    raised. Skipping this line safely is not possible without also skipping the cases below."""
    narrative = "COMPARISON: No prior\nstudies with pneumothorax available."
    assert find_asserted_terms(scannable_text(narrative), TERMS) == ["pneumothorax"]


@pytest.mark.parametrize("narrative", [
    # lower-case findings after "None" (sunbiz on !304)
    "COMPARISON: None\nimaging shows a large right pneumothorax.",
    "COMPARISON: None\nstudy shows a large right pneumothorax.",
    "COMPARISON: None\nexamination demonstrates a large right pneumothorax.",
    "COMPARISON: None\ngiven the history, a large right pneumothorax.",
    "COMPARISON: None available\nimaging shows a large right pneumothorax.",
    # a noun after "No prior" that goes on to state a finding (sunbiz on !304)
    "COMPARISON: No prior\nimaging shows a large right pneumothorax.",
    "COMPARISON: No prior\nstudies show a large right pneumothorax.",
    "COMPARISON: No previous\nradiograph demonstrates a large right pneumothorax.",
    "COMPARISON: No comparison\nexam reveals a large right pneumothorax.",
    "COMPARISON: No prior\nstudies, large right pneumothorax now present.",
    # the same, ending on a closing word (drlalithapranathi on !304)
    "COMPARISON: No prior\nimaging shows a large right pneumothorax, oxygen given.",
    "COMPARISON: No prior\nimaging shows a new large right pneumothorax, no old films available.",
    "COMPARISON: No previous\nfilms show tension pneumothorax, report provided.",
    "COMPARISON: No prior\nradiographs today show new pneumothorax for comparison.",
])
def test_a_finding_on_the_line_after_an_empty_section_phrase_is_scanned(narrative):
    """Each of these was hidden by a rule tried on !304. Main scans them, and must keep doing so."""
    assert find_asserted_terms(scannable_text(narrative), TERMS) == ["pneumothorax"]


# --- a negated list with no comma before its last item ------------------------------------------
@pytest.mark.parametrize("sentence", [
    "No focal consolidation, pleural effusion or pneumothorax is identified.",
    "No pneumothorax, effusion or consolidation is seen.",
    "No acute hemorrhage, mass or effusion is present.",
    "There is no pneumothorax, effusion or consolidation identified.",
    "Lungs are clear without consolidation, effusion or pneumothorax identified.",
    "No pneumothorax, effusion nor consolidation is appreciated.",
    "No pneumothorax, pleural effusion or focal consolidation was found.",
    # words that name or describe a finding stay list items: -megaly, anomaly, early, a place
    "No pleural effusion, pneumothorax or cardiomegaly is seen.",
    "No midline shift, intracranial hemorrhage or mass is seen.",
    "No pneumothorax, effusion or vascular anomaly is seen.",
    "No pneumothorax, effusion or early consolidation is seen.",
])
def test_a_negated_list_without_a_comma_before_its_last_item_flags_nothing(sentence):
    """Reports often leave out the comma before the last item. The last two items then shared one
    segment, and its closing verb made both read as a new statement: a normal chest report raised
    a pneumothorax critical flag. With the comma the sentence already read as a list."""
    assert asserted(sentence) == []
    assert asserted(sentence.replace(" or ", ", or ").replace(" nor ", ", nor ")) == []


def test_an_or_joined_segment_with_an_asserting_item_is_still_a_new_statement():
    """The list reading needs every item bare once the closing verb is set aside."""
    assert asserted("No pleural effusion, a new pneumothorax or hemorrhage is present.") == [
        "pneumothorax", "hemorrhage"]
    assert asserted("No effusion, large pneumothorax or hemorrhage is seen.") == ["pneumothorax", "hemorrhage"]
    assert asserted("No pneumothorax, more or less stable effusion.") == ["effusion"]
    assert asserted("No pneumothorax, more or less unchanged left effusion is seen.") == ["effusion"]
    assert asserted("No effusion, pneumothorax is present or increasing.") == ["pneumothorax"]
    # A verb that does not end the segment is not the list's closing verb: read as before.
    assert "hemorrhage" in asserted("No effusion, consolidation or mass is seen in the region of the hemorrhage.")
    # With no or/nor there is no list to read, and the statement stands.
    assert asserted("No consolidation, pneumothorax is seen.") == ["pneumothorax"]


def test_an_item_with_a_determiner_or_a_hedge_word_is_not_a_list_item():
    """Nobody lists "a hemorrhage" or "possible pneumothorax" under a "no": such an item starts a new
    statement, and the closing verb asserts it, as it did before the list reading. So does a hedge
    or an adverb anywhere in an item, in front of the closing verb too."""
    assert asserted("No midline shift, a hemorrhage or mass is present.") == ["hemorrhage", "mass"]
    assert asserted("No pleural effusion, possible pneumothorax or bulla is seen.") == ["pneumothorax"]
    assert asserted("No effusion, pneumothorax or subtle hemorrhage is seen.") == ["pneumothorax", "hemorrhage"]
    assert asserted("No pleural effusion, pneumothorax or bulla may be present.") == ["pneumothorax"]
    assert asserted("No midline shift, hemorrhage or mass could be present.") == ["hemorrhage", "mass"]
    assert asserted("No pleural effusion, pneumothorax or pneumomediastinum still present.") == ["pneumothorax"]
    assert asserted("No pleural effusion, pneumothorax or bulla probably present.") == ["pneumothorax"]
    assert asserted("No pleural effusion, pneumothorax or bulla presumably present.") == ["pneumothorax"]
    assert asserted("No pleural effusion, pneumothorax or bulla must be present.") == ["pneumothorax"]
    assert asserted("No pleural effusion, pneumothorax or bulla however is seen.") == ["pneumothorax"]
    assert asserted("No pleural effusion, pneumothorax or perhaps bulla is seen.") == ["pneumothorax"]
    # "can be seen" and "has been identified" still close a list.
    assert asserted("No pleural effusion, pneumothorax or hemorrhage can be seen.") == []
    assert asserted("No pleural effusion, pneumothorax or hemorrhage has been identified.") == []


@pytest.mark.parametrize("sentence, expected", [
    # the "and" of "and/or" divides, so the item with the article is in the segment before
    ("No midline shift, a hemorrhage and/or mass is seen.", ["mass"]),
    ("No midline shift, the hemorrhage and/or mass is present.", ["mass"]),
    # and so it is with a comma, or a bare "and", between the items
    ("No midline shift, a hemorrhage, mass or infarct is seen.", ["mass"]),
    ("No midline shift, a hemorrhage and mass or infarct is seen.", ["mass"]),
    ("No pleural effusion, there may be pneumothorax, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, multiple infarcts, hemorrhages or masses are seen.", ["hemorrhage", "mass"]),
    ("No midline shift, multiple hemorrhages or infarcts are seen.", ["hemorrhage"]),
    # a verb in the cue's own segment ends the negative there
    ("No midline shift is seen, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No midline shift identified, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No midline shift has developed, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("There is no pleural effusion seen on the left, pneumothorax or mass is present.", ["pneumothorax", "mass"]),
    # an aside about the study after the negative
    ("No midline shift, prior study not available, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
])
def test_a_new_statement_that_starts_before_the_last_items_is_not_a_negated_list(sentence, expected):
    """The list reading looked at the last items, and in the cue's own segment only for a study word.
    What says that a new statement has begun can stand in any segment from the cue's own on. Then
    the closing verb asserts the last items, as it did before the list reading."""
    assert asserted(sentence) == expected


@pytest.mark.parametrize("sentence", [
    "No focal consolidation, pleural effusion, mass or pneumothorax is identified.",
    "No new consolidation, pleural effusion or pneumothorax is seen.",
    "No evident fracture, hemorrhage or mass is seen.",
    "Without a focal consolidation, pleural effusion or pneumothorax identified.",
    "There has been no midline shift, hemorrhage or mass identified.",
    "On CT, no pleural effusion, pneumothorax or hemorrhage is seen.",
    # nouns and descriptions that only look like a verb that ends the negative
    "No visible fracture, hemorrhage or mass is seen.",
    "No acute displaced fracture, pneumothorax or hemorrhage is seen.",
    "No fracture of the mandible, hemorrhage or mass is seen.",
    "No fracture of the inner table, hemorrhage or mass is seen.",
    "No enhancement of the surgical bed, hemorrhage or mass is seen.",
    "No recurrent bleed, hemorrhage or mass is seen.",
    "No mass related to the pancreas, hemorrhage or pneumothorax is seen.",
    # a finding whose name ends like a study's
    "No air bronchograms, pneumothorax or effusion is seen.",
])
def test_a_plain_list_stays_a_list_whatever_stands_on_its_first_item(sentence):
    """An article, "new" or "evident" on the item right after the cue belongs to that item, a verb
    before the cue ends nothing, and neither does a study word outside the cue's own segment."""
    assert asserted(sentence) == []


@pytest.mark.parametrize("sentence, expected", [
    # any number word, and any word for "some" or "one"
    ("No midline shift, four or five hemorrhages are seen.", ["hemorrhage"]),
    ("No midline shift, few hemorrhages or infarcts are seen.", ["hemorrhage"]),
    ("No midline shift, innumerable hemorrhages or infarcts are seen.", ["hemorrhage"]),
    ("No midline shift, single hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    # whose finding it is, or that it is known
    ("No midline shift, her hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, patient's hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, known hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    # a question mark, and more hedge words
    ("No midline shift, ?hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, hemorrhage? or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, uncertain hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, density suggesting hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    # an "or" that joins no items
    ("No midline shift, hemorrhage with or without mass is seen.", ["hemorrhage"]),
    ("No midline shift, more or less central hemorrhage is seen.", ["hemorrhage"]),
    ("No midline shift, hemorrhage of a centimeter or so is seen.", ["hemorrhage"]),
    ("No midline shift, hemorrhage whether or not traumatic is seen.", ["hemorrhage"]),
    # the negative is closed by another word than "is" or "seen", in the cue's segment or a later one
    ("No midline shift visible, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No midline shift reported on the left, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No lab values provided, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No midline shift shown, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No midline shift, effusion visible, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, hemorrhage visible or mass is seen.", ["hemorrhage", "mass"]),
    # other names for the study, the records and the request
    ("No angiogram, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No mammography, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No fluoroscopy, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No CTPA, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No outside records, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No clinical data, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
])
def test_other_words_of_the_same_kind_end_the_list_reading_too(sentence, expected):
    """Each list rule goes by a kind of word, so the test takes more than one word of each kind. The
    sentence then reads as it did before the list reading."""
    assert asserted(sentence) == expected


def test_bare_items_joined_by_and_or_read_as_main_reads_them():
    """The rest of an "and/or" is never read as the list, so this plain negative keeps the over-flag
    main has."""
    assert asserted("No midline shift, hemorrhage and/or mass is seen.") == ["mass"]


@pytest.mark.parametrize("hedge", ["apparent", "presumed", "potential"])
def test_a_hedge_word_of_224_on_a_list_item_keeps_its_flag(hedge):
    """The list reading takes these from _ASSERTION, where #224 put them."""
    assert asserted(f"No pleural effusion, {hedge} pneumothorax or bulla is seen.") == ["pneumothorax"]


@pytest.mark.parametrize("sentence, expected", [
    ("No prior studies, pneumothorax or pneumomediastinum is seen.", ["pneumothorax"]),
    ("Study without contrast, pneumothorax or pneumomediastinum is present.", ["pneumothorax"]),
    ("No previous imaging available, pneumothorax or hemorrhage is seen.", ["pneumothorax", "hemorrhage"]),
    ("Study without IV contrast, pneumothorax or hemorrhage is present.", ["pneumothorax", "hemorrhage"]),
    ("No prior CT, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No IV contrast was given, pneumothorax or hemorrhage is seen.", ["pneumothorax", "hemorrhage"]),
    ("No priors, pneumothorax or pneumomediastinum is seen.", ["pneumothorax"]),
    ("No prior CXR, pneumothorax or pneumomediastinum is seen.", ["pneumothorax"]),
    ("No prior CT of the chest, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No relevant prior studies, hemorrhage or mass is present.", ["hemorrhage", "mass"]),
    ("No contrast given, pneumothorax or hemorrhage is seen.", ["pneumothorax", "hemorrhage"]),
    ("No history provided, pneumothorax or hemorrhage is present.", ["pneumothorax", "hemorrhage"]),
])
def test_a_list_whose_cue_negates_the_study_is_not_a_negated_list(sentence, expected):
    """A cue whose own segment names the study, the comparison or the request ("no prior studies",
    "without contrast", "no history provided") negates no finding, so what follows is no list of
    negated findings, and its closing verb asserts it, as it did before the list reading. With a
    comma before "or" the findings are still dropped as list items, as on main: a known leftover,
    pinned here."""
    assert asserted(sentence) == expected
    assert asserted(sentence.replace(" or ", ", or ")) == []


def test_a_cue_on_the_study_itself_is_read_narrowly():
    """Only inside the list reading, and a cue after it still negates."""
    assert asserted("No prior pneumothorax.") == []
    assert asserted("No prior studies, no pneumothorax or hemorrhage is seen.") == []
    # Outside the list reading the cue negates as before: a limitation names no finding.
    assert asserted("Study performed without contrast, limiting evaluation for pulmonary embolism.") == []


def test_a_study_word_or_an_adverb_reads_the_sentence_as_main_does():
    """The word rules give up the list reading wherever such a word stands, and the sentence reads as
    it does on main. A finding after "no longer seen" is a new statement, and the over-flags main has
    stay: an over-flag is tolerated, a silenced finding is not."""
    assert {"pneumothorax", "hemorrhage"} <= set(
        asserted("Effusion no longer seen, pneumothorax or hemorrhage is present."))
    assert asserted("No contrast extravasation, pneumothorax or hemorrhage is seen.") == ["pneumothorax", "hemorrhage"]
    assert asserted("No pleural effusion, pneumothorax or hemorrhage clearly seen.") == ["pneumothorax", "hemorrhage"]
    assert asserted("No pleural effusion, pneumothorax or hemorrhage definitely identified.") == [
        "pneumothorax", "hemorrhage"]


def test_a_side_or_a_place_on_a_list_item_is_a_known_leftover():
    """A side or a place on an item cannot be told from a list item ("no midline shift, intracranial
    hemorrhage or mass is seen"), so this pneumothorax stays dropped, where main raises it: a known
    leftover, pinned here."""
    assert asserted("No pleural effusion, left apical pneumothorax or bulla is present.") == []


def test_a_word_that_only_describes_the_finding_stays_a_list_item():
    """"No acute hemorrhage" and "no bilateral effusion" are plain negatives, so such a word on a later
    item does not start a new statement. Main raises both sentences: a known leftover, pinned here."""
    assert asserted("No midline shift, acute hemorrhage or mass is seen.") == []
    assert asserted("No midline shift, scattered hemorrhages or masses are seen.") == []


def test_a_filler_word_or_another_noun_under_the_no_is_a_known_leftover():
    """Main raises these three and the list reading drops them: accepted leftovers, pinned here. A
    filler word after an item is not told from the item, and neither is an aside that opens with
    neither a preposition nor a linking word. A "no" on something that is neither a finding nor the
    study reads as the first item of the list, as a reader takes it."""
    assert asserted("No pleural effusion, pneumothorax or bulla in fact is seen.") == []
    assert asserted("No midline shift, all told, hemorrhage or mass is seen.") == []
    assert asserted("No chest tube, pneumothorax or pneumomediastinum is seen.") == []


@pytest.mark.parametrize("sentence, expected", [
    ("No midline shift, on the other hand, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, in the interim, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, nonetheless, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, status post surgery, hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No midline shift, in addition hemorrhage or mass is seen.", ["hemorrhage", "mass"]),
    ("No pleural effusion, instead pneumothorax or bulla is seen.", ["pneumothorax"]),
    ("No midline shift, hemorrhage or rather mass is seen.", ["hemorrhage", "mass"]),
])
def test_an_item_that_opens_with_a_preposition_or_a_linking_word_is_no_list_item(sentence, expected):
    """An aside between commas, or a linking word in front of an item, is no item of the negated list,
    so the list reading gives way and the closing verb asserts the findings, as on main."""
    assert asserted(sentence) == expected


def test_only_the_opening_word_of_an_item_makes_it_an_aside():
    """The plain list stays negated. So does a place inside the cue's own segment or after a finding,
    a describing word with a hyphen, and "other" on the last item."""
    assert asserted("No midline shift, hemorrhage or mass is seen.") == []
    assert asserted("No evidence of midline shift, hemorrhage or mass is seen.") == []
    assert asserted("No midline shift on the left, hemorrhage or mass is seen.") == []
    assert asserted("No midline shift, hemorrhage on the left or mass is seen.") == []
    assert asserted("No pleural effusion, post-traumatic pneumothorax or hemorrhage is seen.") == []
    assert asserted("No pleural effusion, pneumothorax or other acute abnormality is seen.") == []


# --- a finding that went away -------------------------------------------------------------------

@pytest.mark.parametrize("sentence", [
    "The previously seen right pneumothorax is no longer seen.",
    "Pneumothorax is no longer present.",
    "Right pneumothorax no longer seen after chest tube placement.",
    "The small left apical pneumothorax is no longer visualized on today's exam.",
    "The pneumothorax seen on the prior study is no longer evident.",
    "On the current study, the pneumothorax is no longer apparent.",
    "The pneumothorax is no longer seen compared with the prior study.",
    "The pneumothorax is not visualized on this study.",
    "Pneumothorax is not evident.",
    "The pneumothorax has completely resolved in the interval.",
    "Since the prior study the pneumothorax has completely resolved.",
    "Interval resolution of the right pneumothorax.",
    "There has been complete resolution of the previously noted pneumothorax.",
    "Resolved right pneumothorax.",
])
def test_a_finding_that_the_report_says_is_gone_raises_no_flag(sentence):
    """A follow-up report names the finding to say that it went away. Every one of these raised the
    flag of the finding, and with it a page about something that is no longer there."""
    assert asserted(sentence) == []


@pytest.mark.parametrize("sentence, expected", [
    ("The previously seen bilateral pulmonary emboli are no longer visualized.", []),
    ("The subdural hemorrhage is no longer visible.", []),
    ("The right pneumothorax is no longer seen. New left pneumothorax.", ["pneumothorax"]),
    ("The right pneumothorax is no longer seen. Subdural hemorrhage is present.", ["hemorrhage"]),
    ("Resolved left pneumothorax, new right pneumothorax.", ["pneumothorax"]),
    ("Interval resolution of the hemorrhage. Right pneumothorax.", ["pneumothorax"]),
])
def test_only_the_finding_that_is_gone_loses_its_flag(sentence, expected):
    assert asserted(sentence) == expected


@pytest.mark.parametrize("sentence", [
    # It is still there, or only a part of it is gone.
    "The pneumothorax is no longer seen as clearly.",
    "The pneumothorax is no longer seen extending to the base.",
    "The pneumothorax is no longer seen at the apex.",
    "The pneumothorax is no longer seen today except at the base.",
    "The pneumothorax is not visualized in its entirety.",
    "The pneumothorax has not completely resolved.",
    "The pneumothorax has almost completely resolved.",
    "Near complete resolution of the pneumothorax.",
    "Partial resolution of the pneumothorax.",
    "Interval resolution of the pneumothorax with a small apical rim.",
    "Resolution of the pneumothorax is incomplete.",
    # One state of it is gone, and the finding can still be there.
    "The large right pneumothorax is no longer seen.",
    "Tension pneumothorax is no longer present.",
    # Something else is gone.
    "The chest tube for the pneumothorax is no longer seen.",
    "The mediastinal shift from the pneumothorax is no longer evident.",
    # It was not looked for well enough, or in another study.
    "The pneumothorax is not visible on this lateral view.",
    "The pneumothorax is not visualized on this study due to patient positioning.",
    "The pneumothorax was not visualized on the prior study.",
    # A plan or a doubt.
    "If the pneumothorax is no longer seen, remove the chest tube.",
    "Follow until complete resolution of the pneumothorax.",
    "Not consistent with resolution of the pneumothorax.",
])
def test_a_sentence_that_says_less_than_gone_keeps_the_flag(sentence):
    assert asserted(sentence) == ["pneumothorax"]


@pytest.mark.parametrize("word", (
    "not nearly almost partially near large larger moderate tension active acute new recurrent another "
    "until unless if whether when once but except although though due because despite from for by with "
    "as well clearly completely-expanded component rim edge possibly probably likely unclear cannot may "
    "only still yet also supine portable ?").split())
def test_one_unknown_word_anywhere_in_the_clause_keeps_the_flag(word):
    """The whole clause has to be made of known words. That is what keeps the reading safe: a word that
    could change what the sentence says is never overlooked, whatever it is and wherever it stands."""
    for sentence in ("The previously seen right pneumothorax is no longer seen on this study",
                     "Interval resolution of the right pneumothorax since the prior study"):
        words = sentence.split()
        for place in range(len(words) + 1):
            changed = " ".join(words[:place] + [word] + words[place:]) + "."
            assert asserted(changed) == ["pneumothorax"], changed


@pytest.mark.parametrize("sentence", [
    "The pneumothorax is no longer seen and the lungs are clear.",
    "Right chest tube in place, and the pneumothorax is no longer seen.",
    "The moderate right pneumothorax is no longer seen.",
])
def test_a_longer_sentence_about_a_finding_that_is_gone_is_a_known_over_flag(sentence):
    """The price of reading only a clause that says nothing else: these keep the flag they had."""
    assert asserted(sentence) == ["pneumothorax"]


@pytest.mark.parametrize("sentence", [
    "The pneumothorax is no longer seen (except at the apex).",
    "The pneumothorax is no longer seen - except at the apex.",
    "The pneumothorax is no longer seen; a small apical component remains.",
    "The pneumothorax is no longer seen: a small apical component remains.",
    "The pneumothorax is no longer seen [limited study].",
    "Interval resolution of the right pneumothorax (small residual apical component remains).",
    "Interval resolution of the right pneumothorax - a small apical rim remains.",
    "Resolved right pneumothorax (now moderate on the left).",
    "The pneumothorax is not visualized on this study (limited by patient positioning).",
    "The pneumothorax is not visualized on this study - supine film.",
    "The pneumothorax is not evident: the apex is excluded from the field of view.",
    "If one thing holds - the pneumothorax is no longer seen - remove the chest tube.",
])
def test_a_sentence_that_goes_on_after_the_clause_keeps_the_flag(sentence):
    """A bracket, a dash, a semicolon or a colon ends the clause and not the sentence, and the words
    after it can take the statement back. When only the clause was read, each of these lost its flag,
    although the same sentence with a comma or with no mark at all kept it."""
    assert asserted(sentence) == ["pneumothorax"]


@pytest.mark.parametrize("text", [
    "IMPRESSION: Resolved right pneumothorax.",
    "1. The previously seen right pneumothorax is no longer seen.",
    "1) Interval resolution of the right pneumothorax.",
    "Chest tube removed; the pneumothorax is no longer seen.",
    "Right chest tube in place - the pneumothorax is no longer seen.",
    "The pneumothorax is no longer seen",
    "Interval resolution of the right pneumothorax.\nHeart size is normal.",
])
def test_a_clause_that_ends_its_sentence_reads_as_gone_whatever_stands_before_it(text):
    """Only the end counts: a period, or the end of the text. A heading, a number or another statement
    in front of the clause changes nothing."""
    assert asserted(text) == []


@pytest.mark.parametrize("sentence, expected", [
    ("The pneumothorax is no longer seen compared with the prior chest ct scan.", []),
    ("The pneumothorax is no longer seen since the most recent head ct.", []),
    ("The pneumothorax is no longer seen after chest tube removal.", []),
    ("On this chest ct scan the pneumothorax is no longer seen.", []),
    ("The pneumothorax is no longer seen after head surgery.", ["pneumothorax"]),      # "head" is no word of its own
    ("The pneumothorax is no longer seen since the head injury.", ["pneumothorax"]),
])
def test_the_words_for_a_study_read_as_they_did(sentence, expected):
    assert asserted(sentence) == expected


def test_repeated_words_do_not_slow_the_reading():
    """"Chest ct" and "ct scan" could each be read in two ways, so the time doubled with every repeat
    of them in one clause: 22 took eight seconds, and a few more would have stopped the agent. Every
    word is now read one way only. 24 repeats took half a minute before."""
    import time
    for words in ("chest ct ", "ct scan ", "head ct scan "):
        for sentence in (f"After {words * 24}zzz the pneumothorax is no longer seen.",
                         f"The pneumothorax is no longer seen after {words * 24}zzz.",
                         f"Interval resolution of the pneumothorax since {words * 24}zzz."):
            began = time.perf_counter()
            assert asserted(sentence) == ["pneumothorax"]
            assert time.perf_counter() - began < 1, sentence[:60]


# --- #145: what the study was ordered for is not a finding -----------------------------------------
# A skipped section ends at its first full stop, so the next sentence of a history was scanned:
# "HISTORY: Chest pain. Evaluate for pneumothorax." flagged a normal chest film.
TERMS_145 = ("pneumothorax", "embolism", "hemorrhage", "dissection", "mass", "fracture", "infarct")


def _history(sentence, header="HISTORY", then="TECHNIQUE: Portable view."):
    return (f"{header}: 54-year-old man with chest pain. {sentence}\n{then}\n"
            "FINDINGS: The lungs are clear.\nIMPRESSION: No acute process.")


def _flags_145(report):
    return find_asserted_terms(scannable_text(report), TERMS_145)


@pytest.mark.parametrize("sentence", [
    # asks for a finding
    "Evaluate for pneumothorax.",
    "Please evaluate for pneumothorax.",
    "Evaluate the chest for pneumothorax.",
    "Assess for hemorrhage or infarct.",
    "Evaluate for infarct, hemorrhage, or mass.",
    "Evaluate for new hemorrhage.",
    "Evaluate for recurrent pneumothorax.",
    "Evaluate for the presence of pneumothorax.",
    "Evaluate for acute process such as pneumothorax.",
    "Evaluate for left-sided pneumothorax.",
    "Evaluate for pneumothorax after chest tube removal.",
    "Evaluate for pneumothorax following chest tube removal.",
    "Evaluate for pneumothorax status post biopsy.",
    "To rule out aortic dissection.",
    "Study performed to evaluate for pulmonary embolism.",
    "Fell from a ladder, evaluate for hemorrhage.",
    "Prior infarct, evaluate for hemorrhage.",
    "Chest pain and dyspnea. Evaluate for pulmonary embolism.",
    "Chest pain; evaluate for pneumothorax.",
    "Evaluate for\npneumothorax.",
    "Evaluate for pneumothorax\nChest tube removed.",
    "Evaluate for pneumothorax\n\nChest tube removed.",
    "Evaluate for pneumothorax  Chest tube removed.",
    "Evaluate for pneumothorax",
    # suspects one
    "Concern for pulmonary embolism.",
    "Clinical concern for aortic dissection.",
    "Suspected pulmonary embolism.",
    "Question of pneumothorax.",
    "?pneumothorax.",
    "? pneumothorax.",
    "Pneumothorax?",
    "Is there any hemorrhage?",
    "Are there signs of hemorrhage?",
    "Chest pain, ?pneumothorax.",
    # recalls one
    "History of pulmonary embolism.",
    "Past medical history of stroke and pulmonary embolism in 2019.",
    "Dyspnea, history of pulmonary embolism.",
    "Prior pneumothorax.",
    "Previous pneumothorax treated with a chest tube.",
    "Prior pneumothorax drained.",
    "Prior dissection repaired.",
    "Prior pneumothorax resolved.",
    "Prior suspected infarct.",
    "Previous questionable pneumothorax.",
    "History of possible pulmonary embolism.",
])
def test_what_the_study_was_ordered_for_is_no_finding(sentence):
    assert _flags_145(_history(sentence)) == []


@pytest.mark.parametrize("opening", [
    *(f"{verb} for" for verb in "Evaluate Assess Eval Check Look Screen Evaluation Assessment Looking".split()),
    *(f"Evaluate the {part} for" for part in "patient chest lung head brain neck spine abdomen pelvis".split()),
    *(f"{word} obtained to exclude" for word in (
        "the this a an portable frontal lateral upright expiratory additional chest head brain ct cta mr mri study "
        "studies exam examination image images imaging film films view views radiograph x-ray scan was were").split()),
    *(f"Study {done} to rule out" for done in "obtained performed acquired done ordered requested".split()),
    "Study to r/o", "Exclude",
    "Concern for", "Concerns for", "Suspicion of", "Concerned for", "Question", "Question of", "Query", "Suspected",
    *(f"{much} suspicion for" for much in "Clinical High Low Strong Some".split()), "There is concern for",
    *(f"{when} history of" for when in "Past Prior Previous Remote Distant Medical Surgical Significant".split()),
    "History of", "H/o", "Prior", "Previous", "Remote",
    *(f"Evaluate for {word}" for word in "a any acute new recurrent possible potential suspected underlying".split()),
    "Evaluate for a new", "Evaluate for an underlying", "Evaluate for any new",
    *(f"Evaluate for the {word} of" for word in "presence possibility evidence sign signs".split())])
def test_every_wording_of_a_request_is_left_out(opening):
    assert _flags_145(_history(f"{opening} pneumothorax.")) == []


@pytest.mark.parametrize("join", [", and", ", or", " vs", " versus", ", including", ", such as", "/"])
def test_a_list_that_is_asked_for_is_left_out_whole(join):
    assert _flags_145(_history(f"Evaluate for infarct, hemorrhage{join} mass.")) == []


@pytest.mark.parametrize("sentence, finding", [
    # the request goes on to say how the finding is, or knows that it is there
    ("Evaluate for pneumothorax, which is larger.", "pneumothorax"),
    ("Evaluate for pneumothorax: large right pneumothorax is present.", "pneumothorax"),
    ("Evaluate for pneumothorax (present on the right).", "pneumothorax"),
    ("Evaluate for pneumothorax - moderate on the right.", "pneumothorax"),
    ("Evaluate for change in pneumothorax.", "pneumothorax"),
    ("Evaluate for the pneumothorax.", "pneumothorax"),
    ("Evaluate for pneumothorax status.", "pneumothorax"),
    ("Evaluate for pneumothorax as before.", "pneumothorax"),
    ("Evaluate for hemorrhage of 3 cm.", "hemorrhage"),
    ("Evaluate for hemorrhage expansion.", "hemorrhage"),
    ("Suspected pneumothorax confirmed on CT.", "pneumothorax"),
    ("Pneumothorax worse?", "pneumothorax"),
    ("Evaluate pneumothorax for drainage.", "pneumothorax"),
    ("Follow up pneumothorax.", "pneumothorax"),
    # another finding stands beside the one that is asked for
    ("Evaluate for fracture, right pneumothorax.", "pneumothorax"),
    ("Evaluate for fracture, right pneumothorax, cough.", "pneumothorax"),
    ("Evaluate for fracture: right pneumothorax.", "pneumothorax"),
    ("Evaluate for fracture although pneumothorax on the right.", "pneumothorax"),
    ("Evaluate for fracture Right apical pneumothorax.", "pneumothorax"),
    ("Evaluate for pneumothorax after a fall, seen on the outside film.", "pneumothorax"),
    ("Right pneumothorax, hemorrhage?", "pneumothorax"),
    ("Evaluate for fracture after a fall with hemorrhage.", "hemorrhage"),
    ("Evaluate for hemorrhage in known mass.", "mass"),
    ("Right pneumothorax, evaluate for fracture.", "pneumothorax"),
    ("Hemorrhage on the outside film\nleft MCA infarct?", "hemorrhage"),
    ("History of trauma, pneumothorax.", "pneumothorax"),
    ("History of trauma, pneumothorax, h/o infarct.", "pneumothorax"),
    # the next statement begins with no full stop in between
    ("Evaluate for pneumothorax\nLarge right pneumothorax.", "pneumothorax"),
    ("Evaluate for pneumothorax\nRight apical pneumothorax.", "pneumothorax"),
    ("Evaluate for pneumothorax Right apical pneumothorax.", "pneumothorax"),
    ("EVALUATE FOR PNEUMOTHORAX RIGHT APICAL PNEUMOTHORAX.", "pneumothorax"),
    ("EVALUATE FOR FRACTURE\nRIGHT APICAL PNEUMOTHORAX.", "pneumothorax"),
    # the past finding is there now
    ("Prior pneumothorax is larger today.", "pneumothorax"),
    ("Prior pneumothorax\nis larger today.", "pneumothorax"),
    ("Prior pneumothorax improved.", "pneumothorax"),
    ("Prior suspected pneumothorax confirmed on CT.", "pneumothorax"),
    ("Prior suspected pneumothorax. Now larger.", "pneumothorax"),
    ("Prior pneumothorax reaccumulated.", "pneumothorax"),
    ("Prior pneumothorax visible.", "pneumothorax"),
    ("Prior CT shows subdural hemorrhage.", "hemorrhage"),
    ("Prior CT subdural hemorrhage.", "hemorrhage"),
    ("History of new pneumothorax.", "pneumothorax"),
    ("Prior infarct and acute hemorrhage.", "hemorrhage"),
    ("History of acute aortic dissection yesterday.", "dissection"),
    ("History of acute-on-chronic subdural hemorrhage.", "hemorrhage"),
    ("History of recent pulmonary embolism.", "embolism"),
    ("Dyspnea, history of recently treated pulmonary embolism.", "embolism"),
    ("Known aortic dissection.", "dissection"),
    # a statement, or a doubt that has to page
    ("Large right pneumothorax.", "pneumothorax"),
    ("Possible pneumothorax.", "pneumothorax"),
    ("Cannot exclude pneumothorax.", "pneumothorax"),
    ("Recommend CTA to evaluate for dissection.", "dissection"),
    ("Findings concerning for pulmonary embolism.", "embolism"),
])
def test_a_finding_the_history_states_keeps_its_flag(sentence, finding):
    assert finding in _flags_145(_history(sentence))


# Every word of the lists that keep a flag. One that is missing there would silence a finding.
@pytest.mark.parametrize("word", (
    "known no not without never nor has have had be being do does did improved better worse worsening similar same "
    "smaller bigger less more increase decreased enlargement expanding extending growing spreading recurring evolving "
    "progressing changing size sizable stability status resolution resolving followed active ongoing current "
    "currently today continuing untreated still it its show shows shown showed showing reveals confirms cm mm as"
).split())
def test_a_word_on_how_the_finding_is_keeps_its_flag(word):
    assert _flags_145(_history(f"Evaluate for pneumothorax after the fall, {word} on the right.")) == ["pneumothorax"]


@pytest.mark.parametrize("word", (
    "reaccumulated reaccumulating back came went up found shrunken returns recurs persists remains exists causes looks "
    "appears visible evident apparent obvious huge severe static constant").split())
def test_a_word_beside_the_finding_can_say_that_it_is_there_now(word):
    assert _flags_145(_history(f"Prior pneumothorax {word}.")) == ["pneumothorax"]


@pytest.mark.parametrize("sentence", [
    "Evaluate for acute hemorrhage.", "Concern for acute pulmonary embolism.", "Suspected acute infarct.",
    "Acute hemorrhage?", "Prior infarct, evaluate for acute hemorrhage."])
def test_acute_in_a_question_is_still_a_question(sentence):
    """The word keeps a flag only where the sentence recalls a finding."""
    assert _flags_145(_history(sentence)) == []


@pytest.mark.parametrize("word", ["the", "this", "these", "those", "her", "his", "their"])
def test_a_finding_that_the_request_points_to_is_there(word):
    assert _flags_145(_history(f"Evaluate for {word} pneumothorax.")) == ["pneumothorax"]


_PREPOSITIONS_145 = (
    "about after along among around at because before behind below beneath beside between by despite during following "
    "for from given in into near of off on onto over per post since that through to toward towards under until upon "
    "when where which while who whose with within").split()


@pytest.mark.parametrize("word", _PREPOSITIONS_145 + ["s/p", "h/o", "r/o", "status post", "rule out"])
def test_a_finding_after_a_preposition_is_not_asked_for(word):
    report = _history(f"Evaluate for fracture {word} hemorrhage.")
    assert "hemorrhage" in scannable_text(report)
    assert "fracture" not in scannable_text(report)


@pytest.mark.parametrize("word", (
    "present seen noted visible evident confirmed proven found persists persistent remains unchanged unresolved "
    "stable static similar same larger smaller bigger worse worsening better improved increased decreased enlarged "
    "expanding growing progressing evolving resolving recurrent reaccumulated large small tiny trace moderate massive "
    "huge extensive mild severe right left bilateral right-sided left-sided apical basal").split())
@pytest.mark.parametrize("sentence", ["{}", "now {}", "{} on the right"])
def test_every_word_on_how_the_finding_is_counts_in_the_next_sentence(sentence, word):
    assert _flags_145(_history(f"Prior pneumothorax. {sentence.format(word).capitalize()}.")) == ["pneumothorax"]


@pytest.mark.parametrize("following", [
    *(f"{word} larger" for word in (
        "now still again also today this that these those is are was were has have been appear appears much slightly "
        "on in at the large").split()),
    *(f"larger {word}" for word in _PREPOSITIONS_145 + "as today now again than compared and but".split()),
    "larger", "larger, on the right", "larger (on the right)", "larger - on the right", "it grew", "they grew", "which grew", "yes", "no change",
    "no interval change", *(f"not {word}" for word in "resolved changed treated drained".split()), "not yet resolved"])
def test_the_next_sentence_can_open_and_go_on_in_many_ways(following):
    assert _flags_145(_history(f"Prior pneumothorax. {following.capitalize()}.")) == ["pneumothorax"]


@pytest.mark.parametrize("opening", ["Evaluate for pneumothorax.", "Prior pneumothorax.", "Pneumothorax?"])
@pytest.mark.parametrize("following", [
    "Now larger.", "It reaccumulated.", "Present on the right.", "Yes, on the right.", "No interval change.",
    "3.5 cm on the right."])
def test_the_next_sentence_can_say_that_the_finding_is_there(opening, following):
    assert _flags_145(_history(f"{opening} {following}")) == ["pneumothorax"]


@pytest.mark.parametrize("following", [
    "On warfarin.", "No loss of consciousness.", "Worsening dyspnea.", "Severe headache.",
    "Left arm weakness.", "Left-sided weakness.", "Now with fever.", "This is a portable view.", "Chest tube removed."])
def test_a_next_sentence_about_the_patient_says_nothing_about_the_finding(following):
    assert _flags_145(_history(f"Evaluate for pneumothorax. {following}")) == []


@pytest.mark.parametrize("then, flagged", [
    ("TECHNIQUE: Portable view.", False),
    ("COMPARISON: None.", False),
    ("EXAMINATION: Chest radiograph.", False),
    ("FINDINGS: The heart is normal.", False),
    ("CHEST: The heart is normal.", True),
    ("IMPRESSION: Normal heart.", True),
])
def test_a_request_is_left_out_only_where_the_section_goes_on(then, flagged):
    """Before an organ header or an IMPRESSION the text can be the findings, dictated with no header of
    their own. All of it is scanned, as before."""
    assert _flags_145(_history("Evaluate for pneumothorax.", then=then)) == (["pneumothorax"] if flagged else [])


def test_a_section_word_in_a_sentence_does_not_show_that_the_section_goes_on():
    report = "HISTORY: Chest pain. Evaluate for pneumothorax with portable technique: rotated.\nIMPRESSION: Clear."
    assert _flags_145(report) == ["pneumothorax"]


def test_a_request_at_the_end_of_the_report_is_scanned_as_before():
    assert _flags_145("FINDINGS: Clear.\nINDICATION: Chest pain. Evaluate for pneumothorax.") == ["pneumothorax"]


@pytest.mark.parametrize("header, asks, recalls", [
    ("INDICATION", False, False),
    ("CLINICAL HISTORY", False, False),
    ("TECHNIQUE", False, True),
    ("COMPARISON", False, True),
])
def test_only_a_history_suspects_or_recalls_a_finding(header, asks, recalls):
    """A request reads the same in every skipped section. "Prior pneumothorax" and "Pneumothorax?" do
    not: under COMPARISON they can be the first words of the findings."""
    then = "COMPARISON: None." if header == "TECHNIQUE" else "TECHNIQUE: Portable view."
    assert bool(_flags_145(_history("Obtained to exclude pneumothorax.", header, then))) is asks
    for sentence in ("Prior pneumothorax.", "Question of pneumothorax.", "Pneumothorax?"):
        assert bool(_flags_145(_history(sentence, header, then))) is recalls


@pytest.mark.parametrize("header", [
    "REASON FOR EXAM", "Reason for exam", "REASON FOR EXAMINATION", "REASON FOR STUDY",
    "REASON FOR THE EXAM", "REASON FOR THIS EXAMINATION", "INDICATION FOR EXAM", "INDICATIONS",
    "CLINICAL INFORMATION", "CLINICAL DATA", "CLINICAL QUESTION", "COMPARISONS"])
def test_the_reason_for_the_exam_is_an_indication(header):
    report = f"{header}: Evaluate for pneumothorax.\nFINDINGS: The lungs are clear."
    assert _flags_145(report) == []
    assert _flags_145(report + "\nIMPRESSION: Small pneumothorax.") == ["pneumothorax"]


def test_a_request_after_a_section_word_in_a_sentence_is_scanned_as_before():
    """"technique:" is no header here (#184), so what follows it is the impression's own text."""
    report = ("IMPRESSION: Limited by technique: portable. Evaluate for pneumothorax with an upright film.\n"
              "COMPARISON: None.")
    assert _flags_145(report) == ["pneumothorax"]


@pytest.mark.parametrize("reading", ["any_match_is_a_header", "keep_requests"])
def test_the_readers_that_ask_for_it_see_the_request_as_before(reading):
    report = _history("Evaluate for pneumothorax.")
    assert "Evaluate for pneumothorax" not in scannable_text(report)
    assert "Evaluate for pneumothorax" in scannable_text(report, **{reading: True})


def test_what_stands_beside_the_request_keeps_its_reading():
    assert "after a fall" in scannable_text(_history("Evaluate for fracture after a fall."))
    # In its own sentence the "no" still reaches past it. In a sentence before it, the "rule out" does not.
    assert _flags_145(_history("No fever, evaluate for fracture, hemorrhage.")) == []
    assert _flags_145(_history(
        "RULE OUT INFARCT\n\nLOOK FOR FRACTURE AND HEMORRHAGE\n\nLARGE RIGHT HILAR MASS.")) == ["mass"]


@pytest.mark.parametrize("words", [
    "evaluate for pneumothorax, ", "history of mass and ", "prior previous past ", "? ", "evidence of ", "\n "])
def test_a_history_that_repeats_its_words_is_read_quickly(words):
    import time

    began = time.perf_counter()
    scannable_text(_history(words * 3000))                  # a fifth of a second at most on a laptop
    assert time.perf_counter() - began < 5

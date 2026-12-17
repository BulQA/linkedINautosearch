import pytest

from HR.hr_filter import HrContactFilter, extract_surname_parts, load_filter_config
from HR.outreach_models import Contact, render_message, validate_template, normalize_profile_url


@pytest.fixture(scope="module")
def hr_filter():
    return HrContactFilter(load_filter_config())


def contact(name, headline="", location=""):
    return Contact(full_name=name, profile_url="https://linkedin.com/in/x", headline=headline, location=location)


# ---------- surname extraction ----------

def test_surname_ignores_degree_after_comma():
    assert extract_surname_parts("Nino Beridze, MBA") == ["beridze"]


def test_surname_splits_double_surname():
    assert extract_surname_parts("Gela Lomidze-Kapanadze") == ["lomidze", "kapanadze"]


def test_single_word_name_has_no_surname():
    assert extract_surname_parts("Nino") == []


# ---------- surname rules ----------

@pytest.mark.parametrize("name", [
    "Nino Beridze", "Giorgi Gelashvili", "Mari Kapanadze", "ნინო ბერიძე", "გიორგი გელაშვილი",
    "Нино Беридзе", "Лаша Гелашвили",
])
def test_strong_suffix_is_georgian(hr_filter, name):
    assert hr_filter.has_georgian_surname(contact(name))


@pytest.mark.parametrize("name", ["John Smith", "Anna Ivanova", "Vitalii Pavlenko"])
def test_unmatched_surname_is_rejected(hr_filter, name):
    assert not hr_filter.has_georgian_surname(contact(name))


@pytest.mark.parametrize("name", [
    "Nino Gamsakhurdia", "Nino Todua", "Marika Jinjolava", "Nino Maia",
    "Nino Chikovani", "Nino Ioseliani", "Nino Khevsuri", "Nino Tsereteli",
    "Maria Garcia", "Anna Mariani",
])
def test_latin_suffix_needs_no_location_but_still_requires_hr_title(hr_filter, name):
    assert hr_filter.is_target(contact(name, "Head Of Human Resources Department"))
    assert not hr_filter.is_target(contact(name, "Software Engineer"))


def test_weak_suffix_without_georgia_context_is_rejected(hr_filter):
    assert not hr_filter.has_georgian_surname(contact("Марика Джинджолава"))


def test_weak_suffix_with_georgia_location_is_accepted(hr_filter):
    assert hr_filter.has_georgian_surname(contact("Марика Джинджолава", location="Tbilisi, Georgia"))


def test_georgian_script_weak_suffix_is_accepted_without_location(hr_filter):
    assert hr_filter.has_georgian_surname(contact("ნინო გამსახურდია"))


def test_bare_suffix_is_not_a_surname(hr_filter):
    assert not hr_filter.has_georgian_surname(contact("Nino Dze"))


# ---------- HR title ----------

@pytest.mark.parametrize("headline", [
    "HR Manager at Bank of Georgia", "Senior Recruiter", "Talent Acquisition Specialist",
    "Head of People & Culture", "ადამიანური რესურსების მენეჯერი", "Рекрутер в IT",
])
def test_hr_headline_is_detected(hr_filter, headline):
    assert hr_filter.has_hr_title(headline)


@pytest.mark.parametrize("headline", ["Software Engineer", "Three years of experience", ""])
def test_non_hr_headline_is_rejected(hr_filter, headline):
    assert not hr_filter.has_hr_title(headline)


# ---------- combined ----------

def test_target_requires_both_surname_and_title(hr_filter):
    assert hr_filter.is_target(contact("Nino Beridze", "HR Manager"))


def test_georgian_non_hr_is_not_target(hr_filter):
    assert not hr_filter.is_target(contact("Nino Beridze", "Software Engineer"))


def test_foreign_hr_is_not_target(hr_filter):
    assert not hr_filter.is_target(contact("John Smith", "HR Manager"))


# ---------- templates ----------

def test_render_substitutes_first_name():
    assert render_message("Hi {first_name}!", contact("Nino Beridze")) == "Hi Nino!"


def test_render_keeps_unknown_braces():
    assert render_message("{x} {first_name}", contact("Nino Beridze")) == "{x} Nino"


def test_validate_rejects_empty():
    assert validate_template("   ") is not None


def test_validate_rejects_emoji():
    assert validate_template("Hello 👋") is not None


def test_validate_accepts_normal_text():
    assert validate_template("Hello {first_name}, ищу работу QA.") is None


def test_normalize_url_drops_query_and_slash():
    assert normalize_profile_url("https://www.linkedin.com/in/nino/?miniProfileUrn=x") == "https://www.linkedin.com/in/nino"

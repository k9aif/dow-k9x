"""Later agents never see a reference-corpus file name or an internal agent name as content (2026-12-02).

JOB-20261202-C61A41 (the F22 sample) cited cdd_meridian_comms_relay.md, a precedent program in the
reference corpus, as the program's source document: prior_text() put the view generator's whole record,
including retrieval.sources, into the evidence collector's prompt."""

from k9_dow.agents.src.squad_context import prior_text, source_line

VIEW_RESULT = {"output": {"agent": "DAS ViewGenerator", "view_type": "OV-1", "output": "# OV-1 view text",
                          "retrieval": {"status": "used", "passages": 5,
                                        "sources": ["cdd_meridian_comms_relay.md", "cdd_talon_ground_sensor.md"]}},
               "steps": [{"observation": "x"}], "iterations": 2}


def test_nested_view_record_becomes_its_text():
    text = prior_text({"generated_views": VIEW_RESULT})
    assert "# OV-1 view text" in text
    assert "cdd_meridian_comms_relay" not in text
    assert "DAS ViewGenerator" not in text


def test_plain_and_structured_outputs_unchanged():
    text = prior_text({"criteria": {"output": "1. Operational context"},
                       "model_elements": {"entities": [{"id": "CN-001"}]}})
    assert "1. Operational context" in text and "CN-001" in text


def test_source_line_names_the_submitted_document():
    line = source_line({"filename": "F22_Maintenance_Readiness_Assessment_Request.md"})
    assert "F22_Maintenance_Readiness_Assessment_Request.md" in line
    assert "never a source" in line

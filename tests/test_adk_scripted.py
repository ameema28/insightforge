"""
An ADK agent runs end-to-end through the real ADK Runner with a scripted
(fake) model: the model asks for a tool, ADK executes the real tool, and the
model's final text comes back. No network, no API key.
"""

from google.adk import Agent, Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from agents.tools import data_quality_report
from tests.conftest import ScriptedLlm, fn_call, text


def test_runner_executes_real_tool_with_scripted_model(sample_csv):
    llm = ScriptedLlm(
        script=[fn_call("data_quality_report", file_path=sample_csv), text("done")],
        requests=[],
    )
    agent = Agent(name="scout_under_test", model=llm, instruction="x",
                  tools=[data_quality_report])
    service = InMemorySessionService()
    runner = Runner(app_name="test_app", agent=agent, session_service=service)
    session = service.create_session_sync(app_name="test_app", user_id="u1")

    events = list(runner.run(
        user_id="u1",
        session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part(text="profile it")]),
    ))

    responses = [
        p.function_response.response
        for e in events if e.content and e.content.parts
        for p in e.content.parts if p.function_response
    ]
    assert len(responses) == 1
    assert "DATA QUALITY SCORE" in str(responses[0])
    assert events[-1].content.parts[0].text == "done"
    assert llm.calls == 2

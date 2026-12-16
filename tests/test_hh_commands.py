"""Service commands are answered without the model; help/status/ping only."""
from tools.hh import commands


def test_service_commands_recognized():
    # Given the bot was mentioned as "<@UBOT> help"
    # When the text is matched
    # Then help, помощь, status, статус and ping are service commands, case-insensitive
    assert commands.match_service("<@UBOT> help") == "help"
    assert commands.match_service("<@UBOT>  ПОМОЩЬ") == "help"
    assert commands.match_service("status") == "status"
    assert commands.match_service("<@UBOT> Статус") == "status"
    assert commands.match_service("<@UBOT> ping") == "ping"


def test_ordinary_question_is_not_a_service_command():
    # Given a question that happens to contain a keyword deeper in the sentence
    # When matched
    # Then it goes to the model, not the service path
    assert commands.match_service("<@UBOT> расскажи про статус проекта") is None
    assert commands.match_service("") is None


def test_status_renders_session_and_queue():
    # Given today's session is open and two events wait in the queue
    text = commands.service_reply("status", session="open", queue=2)
    # Then the answer names both facts in plain Russian
    assert "открыта" in text
    assert "2" in text


def test_status_renders_closed_and_missing_session():
    assert "закрыта" in commands.service_reply("статус", session="closed", queue=0)
    assert "не открывалась" in commands.service_reply("status", session="none", queue=0)


def test_help_and_ping_are_static():
    # Given no dynamic data
    # Then help describes what H_H does and ping answers pong
    assert "помощь" in commands.service_reply("help", session="open", queue=0).lower()
    assert commands.service_reply("ping", session="none", queue=0) == "pong"

import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from starlette.testclient import TestClient

import web_app
from answer_runs import AnswerConflict
from conversations import ChatNotFound


class ChatWebTests(unittest.TestCase):
    def setUp(self):
        self.uid, self.cid, self.rid, self.key = (uuid4() for _ in range(4))
        self.origin = "https://rag.example.test"
        self.settings = SimpleNamespace()
        self.enterContext(patch("web_app.required_env", side_effect={
            "PERSONALRAG_WEB_SESSION_SECRET": "test-only", "PERSONALRAG_WEB_ORIGIN": self.origin,
        }.__getitem__))
        self.enterContext(patch("web_app.env_bool", side_effect=lambda k, default: default))
        self.enterContext(patch("web_app.load_settings", return_value=self.settings))
        self.enterContext(patch("web_app.authenticate_password", return_value=self.uid))
        self.profile = self.enterContext(patch("web_app.get_active_user_profile", return_value={"id": self.uid}))
        self.client = self.enterContext(TestClient(web_app.create_app(), base_url=self.origin))
        self.client.headers["Origin"] = self.origin
        self.url = f"/api/conversations/{self.cid}/answers"
        self.body = {"query": "问题", "client_request_id": str(self.key)}

    def login(self):
        res = self.client.post("/api/auth/login", json={"login_name": "test", "password": "example-only"})
        self.assertEqual(res.status_code, 200)

    def test_auth_and_input(self):
        self.assertEqual(self.client.post(self.url, json=self.body).status_code, 401)
        self.login()
        self.assertEqual(self.client.post(self.url, headers={"Origin":"https://other.test"}, json=self.body).status_code, 403)
        for bad in (None, [], {}, dict(self.body, query=" "), dict(self.body, client_request_id=1),
                    dict(self.body, user_id=str(uuid4())), dict(self.body, query="a"*4001)):
            self.assertEqual(self.client.post(self.url, json=bad).status_code, 400)
        self.assertEqual(self.client.post("/api/conversations/bad/answers", json=self.body).status_code, 400)
        self.profile.return_value = None
        self.assertEqual(self.client.get("/api/conversations").status_code, 401)

    def test_create_ask_and_replay(self):
        self.login()
        with patch("web_chat.create_conversation", return_value=self.cid) as create:
            response = self.client.post("/api/conversations", json={"title":" 新问题 "})
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["conversation_id"], str(self.cid))
            create.assert_called_once_with(self.settings, self.uid, "新问题")
        result = dict(run_id=self.rid, status="succeeded", answer="回答 [1]", error_summary="private",
                      citations=[dict(document_id=self.cid, citation_no=1, quote="摘录")])
        with (
            patch("chat_service.prepare_answer_run", side_effect=[
                dict(created=True, run_id=self.rid), dict(created=False, run_id=self.rid)]) as prepare,
            patch("chat_service.create_chat_model") as model,
            patch("chat_service.generate_system_message") as generate,
            patch("chat_service.finish_answer_run"),
            patch("chat_service.get_answer_run_result", return_value=result),
        ):
            for _ in range(2):
                response = self.client.post(self.url, json=self.body)
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response.headers["cache-control"])
                self.assertEqual(response.json()["citations"][0]["document_id"], str(self.cid))
                self.assertNotIn("private", response.text)
            prepare.assert_called_with(self.settings, self.uid, self.cid, "问题", self.key)
            generate.assert_called_once()
            model.assert_called_once()

    def test_conflicts_missing_and_errors(self):
        self.login()
        for exc, code in [(AnswerConflict(),409), (ChatNotFound(),404), (ValueError("private"),502)]:
            with patch("web_chat.ask_question", side_effect=exc):
                response = self.client.post(self.url, json=self.body)
                self.assertEqual(response.status_code, code)
                self.assertNotIn("private",response.text)

    def test_history_and_run_scoped_to_session(self):
        self.login()
        with patch("web_chat.list_conversations", return_value=[]) as listing:
            self.assertEqual(self.client.get("/api/conversations").json(), {"conversations":[]})
            listing.assert_called_once_with(self.settings,self.uid)
        with patch("web_chat.list_messages", side_effect=ChatNotFound()) as messages:
            self.assertEqual(self.client.get(f"/api/conversations/{self.cid}/messages").status_code,404)
            messages.assert_called_once_with(self.settings,self.uid,self.cid)
        with patch("web_chat.get_answer_run_result", side_effect=ChatNotFound()) as fetch:
            self.assertEqual(self.client.get(f"/api/answer-runs/{self.rid}").status_code,404)
            fetch.assert_called_once_with(self.settings,self.uid,self.rid)

    def test_running_and_failed_replays_do_not_invoke_model(self):
        self.login()
        for status in ("running", "failed"):
            with (
                patch("chat_service.prepare_answer_run", return_value=dict(created=False, run_id=self.rid)),
                patch("chat_service.get_answer_run_result", return_value={
                    "run_id":self.rid, "status":status, "error_summary":"private",
                }),
                patch("chat_service.create_chat_model") as model,
            ):
                response = self.client.post(self.url, json=self.body)
                self.assertEqual(response.json()["status"], status)
                self.assertNotIn("private", response.text)
                model.assert_not_called()

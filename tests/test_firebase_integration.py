"""Tests verifying Firebase config, Firestore subcollection rules, and frontend SDK wiring."""

from __future__ import annotations

import unittest
from pathlib import Path

from app.config import ROOT_DIR, Settings


class FirebaseIntegrationTests(unittest.TestCase):
    def test_public_config_includes_measurement_id_without_secrets(self) -> None:
        settings = Settings(
            port=8080,
            host="0.0.0.0",
            app_env="development",
            gemini_api_key="server-only-gemini-secret",
            gemini_model="gemini-2.5-flash",
            google_search_api_key="server-only-search-secret",
            google_search_engine_id="cx-123",
            firebase_web_api_key="public-web-api-key",
            firebase_auth_domain="autonomous-research-assistant.firebaseapp.com",
            firebase_project_id="autonomous-research-assistant",
            firebase_storage_bucket="autonomous-research-assistant.firebasestorage.app",
            firebase_messaging_sender_id="660874532041",
            firebase_app_id="1:660874532041:web:7989875d9965f17b9ba918",
            firebase_enable_google_signin=False,
            firebase_measurement_id="G-81D9EQL91H",
        )
        pub = settings.public_config()
        self.assertTrue(pub["firebaseConfigured"])
        fb = pub["firebaseConfig"]
        self.assertEqual(fb["projectId"], "autonomous-research-assistant")
        self.assertEqual(fb["measurementId"], "G-81D9EQL91H")
        self.assertNotIn("server-only-gemini-secret", str(pub))
        self.assertNotIn("server-only-search-secret", str(pub))

    def test_firestore_rules_enforce_user_subcollection_isolation(self) -> None:
        rules_text = (ROOT_DIR / "firestore.rules").read_text(encoding="utf-8")
        self.assertIn("match /users/{userId}", rules_text)
        self.assertIn("match /profile/{documentId}", rules_text)
        self.assertIn("match /research/{researchId}", rules_text)
        self.assertIn("request.auth != null", rules_text)
        self.assertIn("request.auth.uid == userId", rules_text)
        self.assertIn("resource.data.userId == request.auth.uid", rules_text)
        self.assertIn("request.resource.data.userId == request.auth.uid", rules_text)
        self.assertIn("allow read, write: if false;", rules_text)

    def test_firebase_js_module_contract_and_no_frontend_secrets(self) -> None:
        fb_js = (ROOT_DIR / "js" / "firebase.js").read_text(encoding="utf-8")
        app_js = (ROOT_DIR / "js" / "app.js").read_text(encoding="utf-8")
        index_html = (ROOT_DIR / "index.html").read_text(encoding="utf-8")

        # Firebase v11 modular SDK, singleton init, and guarded Analytics
        self.assertIn('FIREBASE_VERSION = "11.1.0"', fb_js)
        self.assertIn("https://www.gstatic.com/firebasejs/${FIREBASE_VERSION}", fb_js)
        self.assertIn("getApps().length", fb_js)
        self.assertIn("analyticsMod.isSupported()", fb_js)

        # Auth lifecycle including password reset & persistence
        self.assertIn("signInWithEmailAndPassword", fb_js)
        self.assertIn("createUserWithEmailAndPassword", fb_js)
        self.assertIn("sendPasswordResetEmail", fb_js)
        self.assertIn("signOut", fb_js)
        self.assertIn("browserLocalPersistence", fb_js)
        self.assertIn("forgot-password-btn", index_html)
        self.assertIn("sendPasswordReset", app_js)

        # Hierarchical Firestore collections, ownership checks, and server timestamps
        self.assertIn('"users", user.uid, "profile", "info"', fb_js)
        self.assertIn('"users", uid, "research"', fb_js)
        self.assertIn("serverTimestamp()", fb_js)
        self.assertIn("assertAuthenticatedOwner", fb_js)
        self.assertIn("deleteResearchSession", fb_js)

        # Ensure no Gemini API credentials or direct Gemini endpoints appear in frontend files
        for frontend_file in (
            Path(ROOT_DIR / "index.html"),
            Path(ROOT_DIR / "js" / "firebase.js"),
            Path(ROOT_DIR / "js" / "app.js"),
            Path(ROOT_DIR / "js" / "api.js"),
            Path(ROOT_DIR / "js" / "markdown.js"),
        ):
            content = frontend_file.read_text(encoding="utf-8")
            self.assertNotIn("AIza", content)
            self.assertNotIn("generativelanguage.googleapis.com", content)
            self.assertNotIn("GOOGLE_SEARCH_API_KEY", content)


if __name__ == "__main__":
    unittest.main()

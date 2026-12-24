from unittest.mock import Mock, patch

import pytest
from flask import Flask


@pytest.fixture
def app():
    app = Flask(__name__)
    return app


@pytest.mark.unit
class TestModelsListResource:

    def test_returns_models(self, app):
        from docsgpt.api.user.models.routes import ModelsListResource

        mock_model = Mock()
        mock_model.to_dict.return_value = {
            "id": "gpt-4",
            "name": "GPT-4",
            "provider": "openai",
        }

        mock_registry = Mock()
        mock_registry.get_enabled_models.return_value = [mock_model]
        mock_registry.get_hidden_models.return_value = []
        mock_registry.default_model_id = "gpt-4"

        with patch(
            "docsgpt.api.user.models.routes.ModelRegistry.get_instance",
            return_value=mock_registry,
        ):
            with app.test_request_context("/api/models"):
                response = ModelsListResource().get()

        assert response.status_code == 200
        assert response.json["count"] == 1
        assert response.json["default_model_id"] == "gpt-4"
        assert response.json["models"][0]["id"] == "gpt-4"

    def test_returns_empty_models(self, app):
        from docsgpt.api.user.models.routes import ModelsListResource

        mock_registry = Mock()
        mock_registry.get_enabled_models.return_value = []
        mock_registry.get_hidden_models.return_value = []
        mock_registry.default_model_id = None

        with patch(
            "docsgpt.api.user.models.routes.ModelRegistry.get_instance",
            return_value=mock_registry,
        ):
            with app.test_request_context("/api/models"):
                response = ModelsListResource().get()

        assert response.status_code == 200
        assert response.json["count"] == 0
        assert response.json["models"] == []

    def test_hidden_models_are_listed_apart_from_the_ones_on_offer(self, app):
        from docsgpt.api.user.models.routes import ModelsListResource
        from docsgpt.core.model_settings import AvailableModel, ModelProvider

        registry = Mock(default_model_id="acme-2")
        registry.get_enabled_models.return_value = [AvailableModel("acme-2", ModelProvider.OPENAI, "Acme 2")]
        registry.get_hidden_models.return_value = [
            AvailableModel("acme-1", ModelProvider.OPENAI, "Acme 1", hidden=True)
        ]
        with patch("docsgpt.api.user.models.routes.ModelRegistry.get_instance", return_value=registry):
            with app.test_request_context("/api/models"):
                body = ModelsListResource().get().json

        assert [m["id"] for m in body["models"]] == ["acme-2"]
        assert body["count"] == 1
        assert "hidden" not in body["models"][0]
        (hidden,) = body["hidden_models"]
        assert (hidden["id"], hidden["display_name"], hidden["hidden"]) == ("acme-1", "Acme 1", True)

    def test_returns_500_on_error(self, app):
        from docsgpt.api.user.models.routes import ModelsListResource

        with patch(
            "docsgpt.api.user.models.routes.ModelRegistry.get_instance",
            side_effect=Exception("Registry error"),
        ):
            with app.test_request_context("/api/models"):
                response = ModelsListResource().get()

        assert response.status_code == 500

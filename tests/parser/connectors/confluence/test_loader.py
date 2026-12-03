"""Tests for docsgpt/parser/connectors/confluence/loader.py"""

import os
import tempfile
from tests.parser.connectors.token_patch import patch_tokens
from unittest.mock import MagicMock, patch

import pytest
import requests



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_loader(token_info=None):
    """Create a ConfluenceLoader with mocked auth/session dependencies."""
    if token_info is None:
        token_info = {
            "access_token": "test_at",
            "refresh_token": "test_rt",
            "cloud_id": "test_cloud",
        }

    with patch("docsgpt.parser.connectors.confluence.loader.ConfluenceAuth") as MockAuth:
        mock_auth = MagicMock()
        token_info = token_info
        MockAuth.return_value = mock_auth

        from docsgpt.parser.connectors.confluence.loader import ConfluenceLoader
        with patch_tokens(token_info):
            loader = ConfluenceLoader("session_tok")

    loader.auth = mock_auth
    return loader


def _mock_response(json_data, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        http_err = requests.exceptions.HTTPError(response=MagicMock(status_code=status_code))
        http_err.response = MagicMock(status_code=status_code)
        resp.raise_for_status.side_effect = http_err
    return resp


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def loader():
    return _make_loader()


# ---------------------------------------------------------------------------
# Init
# ---------------------------------------------------------------------------


class TestConfluenceLoaderInit:
    pass

    @pytest.mark.unit
    def test_init_sets_attributes(self, loader):
        assert loader.session_token == "session_tok"
        assert loader.access_token == "test_at"
        assert loader.connection_id == "conn-1"
        assert loader.cloud_id == "test_cloud"
        assert loader.next_page_token is None
        assert "test_cloud" in loader.base_url
        assert "test_cloud" in loader.download_base

    @pytest.mark.unit
    def test_headers_include_bearer_token(self, loader):
        headers = loader._headers()
        assert headers["Authorization"] == "Bearer test_at"
        assert headers["Accept"] == "application/json"


# ---------------------------------------------------------------------------
# load_data routing
# ---------------------------------------------------------------------------


class TestLoadData:
    pass

    @pytest.mark.unit
    def test_load_data_with_file_ids(self, loader):
        loader._load_pages_by_ids = MagicMock(return_value=[MagicMock()])
        docs = loader.load_data({"file_ids": ["page1", "page2"]})
        loader._load_pages_by_ids.assert_called_once_with(
            ["page1", "page2"], False, None
        )
        assert len(docs) == 1

    @pytest.mark.unit
    def test_load_data_with_folder_id(self, loader):
        loader._list_pages_in_space = MagicMock(return_value=[MagicMock()])
        docs = loader.load_data({"folder_id": "space123"})
        loader._list_pages_in_space.assert_called_once_with(
            "space123", 100, False, None, None
        )
        assert len(docs) == 1

    @pytest.mark.unit
    def test_load_data_no_ids_lists_spaces(self, loader):
        loader._list_spaces = MagicMock(return_value=[MagicMock(), MagicMock()])
        docs = loader.load_data({})
        loader._list_spaces.assert_called_once_with(100, None, None)
        assert len(docs) == 2

    @pytest.mark.unit
    def test_load_data_resets_next_page_token(self, loader):
        loader.next_page_token = "old_token"
        loader._list_spaces = MagicMock(return_value=[])
        loader.load_data({})
        assert loader.next_page_token is None

    @pytest.mark.unit
    def test_load_data_passes_list_only(self, loader):
        loader._load_pages_by_ids = MagicMock(return_value=[])
        loader.load_data({"file_ids": ["p1"], "list_only": True})
        loader._load_pages_by_ids.assert_called_once_with(["p1"], True, None)

    @pytest.mark.unit
    def test_load_data_passes_page_token_and_search(self, loader):
        loader._list_pages_in_space = MagicMock(return_value=[])
        loader.load_data({
            "folder_id": "sp1",
            "page_token": "cursor123",
            "search_query": "test query",
        })
        loader._list_pages_in_space.assert_called_once_with(
            "sp1", 100, False, "cursor123", "test query"
        )


# ---------------------------------------------------------------------------
# _list_spaces
# ---------------------------------------------------------------------------


class TestListSpaces:
    pass

    @pytest.mark.unit
    def test_returns_documents_for_spaces(self, loader):
        data = {
            "results": [
                {"id": "s1", "name": "Engineering", "key": "ENG", "createdAt": "2025-01-01"},
                {"id": "s2", "name": "Design", "key": "DES", "createdAt": "2025-01-02"},
            ],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(data)):
            docs = loader._list_spaces(10, None, None)

        assert len(docs) == 2
        assert docs[0].doc_id == "s1"
        assert docs[0].extra_info["file_name"] == "Engineering"
        assert docs[0].extra_info["is_folder"] is True
        assert docs[0].extra_info["mime_type"] == "folder"

    @pytest.mark.unit
    def test_search_query_filters_spaces(self, loader):
        data = {
            "results": [
                {"id": "s1", "name": "Engineering", "key": "ENG"},
                {"id": "s2", "name": "Marketing", "key": "MKT"},
            ],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(data)):
            docs = loader._list_spaces(10, None, "marketing")

        assert len(docs) == 1
        assert docs[0].doc_id == "s2"

    @pytest.mark.unit
    def test_search_query_case_insensitive(self, loader):
        data = {
            "results": [
                {"id": "s1", "name": "Engineering", "key": "ENG"},
            ],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(data)):
            docs = loader._list_spaces(10, None, "ENGINEERING")

        assert len(docs) == 1

    @pytest.mark.unit
    def test_sets_next_page_token_from_links(self, loader):
        data = {
            "results": [{"id": "s1", "name": "Space1", "key": "S1"}],
            "_links": {
                "next": "/wiki/api/v2/spaces?cursor=next_cursor_val"
            },
        }
        with patch("requests.get", return_value=_mock_response(data)):
            loader._list_spaces(10, None, None)

        assert loader.next_page_token == "next_cursor_val"

    @pytest.mark.unit
    def test_no_next_link_sets_none(self, loader):
        data = {
            "results": [],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(data)):
            loader._list_spaces(10, None, None)

        assert loader.next_page_token is None

    @pytest.mark.unit
    def test_passes_cursor_param(self, loader):
        data = {"results": [], "_links": {}}
        with patch("requests.get", return_value=_mock_response(data)) as mock_get:
            loader._list_spaces(10, "my_cursor", None)

        call_kwargs = mock_get.call_args
        assert call_kwargs[1]["params"].get("cursor") == "my_cursor"


# ---------------------------------------------------------------------------
# _list_pages_in_space
# ---------------------------------------------------------------------------


class TestListPagesInSpace:
    pass

    @pytest.mark.unit
    def test_returns_documents_for_pages(self, loader):
        data = {
            "results": [
                {
                    "id": "p1",
                    "title": "Getting Started",
                    "version": {"createdAt": "2025-01-01"},
                    "createdAt": "2024-12-01",
                },
            ],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(data)):
            docs = loader._list_pages_in_space("space1", 10, True, None, None)

        assert len(docs) == 1
        assert docs[0].doc_id == "p1"
        assert docs[0].extra_info["file_name"] == "Getting Started"
        assert docs[0].extra_info["is_folder"] is False

    @pytest.mark.unit
    def test_search_query_filters_pages(self, loader):
        data = {
            "results": [
                {"id": "p1", "title": "Getting Started"},
                {"id": "p2", "title": "Advanced Topics"},
            ],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(data)):
            docs = loader._list_pages_in_space("space1", 10, True, None, "advanced")

        assert len(docs) == 1
        assert docs[0].doc_id == "p2"

    @pytest.mark.unit
    def test_sets_next_page_token(self, loader):
        data = {
            "results": [],
            "_links": {"next": "/wiki/api/v2/spaces/s1/pages?cursor=pagetoken"},
        }
        with patch("requests.get", return_value=_mock_response(data)):
            loader._list_pages_in_space("space1", 10, True, None, None)

        assert loader.next_page_token == "pagetoken"

    @pytest.mark.unit
    def test_list_only_excludes_content(self, loader):
        data = {
            "results": [
                {"id": "p1", "title": "Page One", "body": {"storage": {"value": "CONTENT"}}},
            ],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(data)):
            docs = loader._list_pages_in_space("space1", 10, True, None, None)

        # list_only=True means load_content=False -> text should be ""
        assert docs[0].text == ""

    @pytest.mark.unit
    def test_passes_cursor_param(self, loader):
        data = {"results": [], "_links": {}}
        with patch("requests.get", return_value=_mock_response(data)) as mock_get:
            loader._list_pages_in_space("space1", 10, True, "my_cursor", None)

        call_kwargs = mock_get.call_args
        assert call_kwargs[1]["params"].get("cursor") == "my_cursor"


# ---------------------------------------------------------------------------
# _load_pages_by_ids
# ---------------------------------------------------------------------------


class TestLoadPagesByIds:
    pass

    @pytest.mark.unit
    def test_loads_single_page(self, loader):
        page_data = {
            "id": "p1",
            "title": "My Page",
            "body": {"storage": {"value": "<p>Hello</p>"}},
            "version": {"createdAt": "2025-01-01"},
        }
        with patch("requests.get", return_value=_mock_response(page_data)):
            docs = loader._load_pages_by_ids(["p1"], False, None)

        assert len(docs) == 1
        assert docs[0].doc_id == "p1"
        assert docs[0].text == "<p>Hello</p>"

    @pytest.mark.unit
    def test_list_only_returns_empty_text(self, loader):
        page_data = {
            "id": "p1",
            "title": "My Page",
            "body": {"storage": {"value": "<p>Hello</p>"}},
        }
        with patch("requests.get", return_value=_mock_response(page_data)):
            docs = loader._load_pages_by_ids(["p1"], True, None)

        assert docs[0].text == ""

    @pytest.mark.unit
    def test_search_query_filters_pages(self, loader):
        page1 = {"id": "p1", "title": "Getting Started"}
        page2 = {"id": "p2", "title": "Advanced Guide"}

        with patch("requests.get", side_effect=[_mock_response(page1), _mock_response(page2)]):
            docs = loader._load_pages_by_ids(["p1", "p2"], True, "advanced")

        assert len(docs) == 1
        assert docs[0].doc_id == "p2"

    @pytest.mark.unit
    def test_http_error_skips_page(self, loader):
        err_resp = _mock_response({}, status_code=404)

        with patch("requests.get", return_value=err_resp):
            docs = loader._load_pages_by_ids(["bad_id"], False, None)

        assert docs == []

    @pytest.mark.unit
    def test_loads_multiple_pages(self, loader):
        page1 = {"id": "p1", "title": "Page 1", "body": {"storage": {"value": "text1"}}}
        page2 = {"id": "p2", "title": "Page 2", "body": {"storage": {"value": "text2"}}}

        with patch("requests.get", side_effect=[_mock_response(page1), _mock_response(page2)]):
            docs = loader._load_pages_by_ids(["p1", "p2"], False, None)

        assert len(docs) == 2


# ---------------------------------------------------------------------------
# _page_to_document
# ---------------------------------------------------------------------------


class TestPageToDocument:
    pass

    @pytest.mark.unit
    def test_basic_page_metadata(self, loader):
        page = {
            "id": "p1",
            "title": "Test Page",
            "createdAt": "2024-01-01",
            "version": {"createdAt": "2025-01-01"},
            "spaceId": "s1",
        }
        doc = loader._page_to_document(page, load_content=False)

        assert doc.doc_id == "p1"
        assert doc.extra_info["file_name"] == "Test Page"
        assert doc.extra_info["is_folder"] is False
        assert doc.extra_info["source"] == "confluence"
        assert doc.extra_info["mime_type"] == "text/html"
        assert doc.extra_info["created_time"] == "2024-01-01"
        assert doc.extra_info["modified_time"] == "2025-01-01"
        assert doc.extra_info["cloud_id"] == "test_cloud"
        assert doc.extra_info["space_id"] == "s1"

    @pytest.mark.unit
    def test_loads_body_when_load_content_true(self, loader):
        page = {
            "id": "p1",
            "title": "Page",
            "body": {"storage": {"value": "<p>content</p>"}},
        }
        doc = loader._page_to_document(page, load_content=True)
        assert doc.text == "<p>content</p>"

    @pytest.mark.unit
    def test_empty_text_when_load_content_false(self, loader):
        page = {
            "id": "p1",
            "title": "Page",
            "body": {"storage": {"value": "<p>content</p>"}},
        }
        doc = loader._page_to_document(page, load_content=False)
        assert doc.text == ""

    @pytest.mark.unit
    def test_size_set_from_text_length(self, loader):
        text = "<p>content</p>"
        page = {
            "id": "p1",
            "title": "Page",
            "body": {"storage": {"value": text}},
        }
        doc = loader._page_to_document(page, load_content=True)
        assert doc.extra_info["size"] == len(text)

    @pytest.mark.unit
    def test_size_none_when_no_content(self, loader):
        page = {"id": "p1", "title": "Page"}
        doc = loader._page_to_document(page, load_content=False)
        assert doc.extra_info["size"] is None

    @pytest.mark.unit
    def test_space_id_from_param_takes_precedence(self, loader):
        page = {"id": "p1", "title": "Page", "spaceId": "page_space"}
        doc = loader._page_to_document(page, load_content=False, space_id="override_space")
        assert doc.extra_info["space_id"] == "override_space"

    @pytest.mark.unit
    def test_version_not_dict_sets_none_modified_time(self, loader):
        page = {"id": "p1", "title": "Page", "version": "1"}
        doc = loader._page_to_document(page, load_content=False)
        assert doc.extra_info["modified_time"] is None

    @pytest.mark.unit
    def test_body_not_dict_produces_empty_text(self, loader):
        page = {"id": "p1", "title": "Page", "body": "raw_string"}
        doc = loader._page_to_document(page, load_content=True)
        assert doc.text == ""


# ---------------------------------------------------------------------------
# _extract_cursor (static method)
# ---------------------------------------------------------------------------


class TestExtractCursor:
    pass

    @pytest.mark.unit
    def test_extracts_cursor_from_link(self):
        from docsgpt.parser.connectors.confluence.loader import ConfluenceLoader
        link = "/wiki/api/v2/spaces?limit=10&cursor=abc123"
        result = ConfluenceLoader._extract_cursor(link)
        assert result == "abc123"

    @pytest.mark.unit
    def test_returns_none_for_no_link(self):
        from docsgpt.parser.connectors.confluence.loader import ConfluenceLoader
        assert ConfluenceLoader._extract_cursor(None) is None

    @pytest.mark.unit
    def test_returns_none_for_link_without_cursor(self):
        from docsgpt.parser.connectors.confluence.loader import ConfluenceLoader
        link = "/wiki/api/v2/spaces?limit=10"
        assert ConfluenceLoader._extract_cursor(link) is None

    @pytest.mark.unit
    def test_returns_first_cursor_value(self):
        from docsgpt.parser.connectors.confluence.loader import ConfluenceLoader
        link = "/wiki/api/v2/spaces?cursor=val1&cursor=val2"
        result = ConfluenceLoader._extract_cursor(link)
        assert result == "val1"


# ---------------------------------------------------------------------------
# download_to_directory
# ---------------------------------------------------------------------------


class TestDownloadToDirectory:
    pass

    @pytest.mark.unit
    def test_creates_directory(self, loader):
        loader._download_page = MagicMock(return_value=True)
        loader._download_page_attachments = MagicMock(return_value=0)

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "confluence_out")
            result = loader.download_to_directory(
                target, {"file_ids": ["p1"], "folder_ids": []}
            )

        assert result["source_type"] == "confluence"
        assert result["files_downloaded"] == 1

    @pytest.mark.unit
    def test_empty_result_when_nothing_downloaded(self, loader):
        loader._download_page = MagicMock(return_value=False)
        loader._download_page_attachments = MagicMock(return_value=0)

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "confluence_out")
            result = loader.download_to_directory(
                target, {"file_ids": ["p1"], "folder_ids": []}
            )

        assert result["empty_result"] is True
        assert result["files_downloaded"] == 0

    @pytest.mark.unit
    def test_string_file_ids_converted_to_list(self, loader):
        loader._download_page = MagicMock(return_value=True)
        loader._download_page_attachments = MagicMock(return_value=0)
        loader._download_space = MagicMock(return_value=0)

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out")
            result = loader.download_to_directory(
                target, {"file_ids": "p1", "folder_ids": "sp1"}
            )

        loader._download_page.assert_called_once_with("p1", target)
        loader._download_space.assert_called_once_with("sp1", target)
        assert result["files_downloaded"] == 1

    @pytest.mark.unit
    def test_folder_ids_trigger_download_space(self, loader):
        loader._download_space = MagicMock(return_value=5)

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out")
            result = loader.download_to_directory(
                target, {"file_ids": [], "folder_ids": ["space1"]}
            )

        loader._download_space.assert_called_once_with("space1", target)
        assert result["files_downloaded"] == 5

    @pytest.mark.unit
    def test_attachments_counted(self, loader):
        loader._download_page = MagicMock(return_value=True)
        loader._download_page_attachments = MagicMock(return_value=3)

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out")
            result = loader.download_to_directory(
                target, {"file_ids": ["p1"], "folder_ids": []}
            )

        assert result["files_downloaded"] == 4  # 1 page + 3 attachments

    @pytest.mark.unit
    def test_uses_self_config_when_no_source_config(self, loader):
        loader.config = {"file_ids": ["p2"], "folder_ids": []}
        loader._download_page = MagicMock(return_value=True)
        loader._download_page_attachments = MagicMock(return_value=0)

        with tempfile.TemporaryDirectory() as tmpdir:
            target = os.path.join(tmpdir, "out")
            loader.download_to_directory(target)

        loader._download_page.assert_called_with("p2", target)


# ---------------------------------------------------------------------------
# _download_page
# ---------------------------------------------------------------------------


class TestDownloadFileUrls:
    BASE = "https://acme.atlassian.net/wiki"

    @staticmethod
    def _file_resp(content=b"PDF"):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.iter_content = MagicMock(return_value=[content])
        return resp

    def _page(self, links):
        return _mock_response({
            "id": "p1", "title": "My Page", "body": {"storage": {"value": "<p>x</p>"}}, "_links": links,
        })

    def _attachments(self, links):
        return _mock_response({
            "results": [{
                "id": "att1", "title": "doc.pdf", "mediaType": "application/pdf",
                "_links": {"download": "/download/att1", "webui": "/pages/viewpageattachments.action?pageId=p1"},
            }],
            "_links": links,
        })

    @pytest.mark.unit
    def test_pages_and_attachments_get_their_web_links(self, loader):
        responses = [
            self._page({"webui": "/spaces/ENG/pages/p1/My+Page", "base": self.BASE}),
            self._attachments({"base": self.BASE}),
            self._file_resp(),
        ]
        with patch("requests.get", side_effect=responses):
            with tempfile.TemporaryDirectory() as tmpdir:
                result = loader.download_to_directory(tmpdir, {"file_ids": ["p1"]})

        assert result["file_urls"] == {
            "My Page.html": f"{self.BASE}/spaces/ENG/pages/p1/My+Page",
            "doc.pdf": f"{self.BASE}/pages/viewpageattachments.action?pageId=p1",
        }

    @pytest.mark.unit
    def test_page_without_base_takes_the_sites_from_a_listing(self, loader):
        responses = [
            self._page({"webui": "/spaces/ENG/pages/p1/My+Page"}),
            self._attachments({"base": self.BASE}),
            self._file_resp(),
        ]
        with patch("requests.get", side_effect=responses):
            with tempfile.TemporaryDirectory() as tmpdir:
                result = loader.download_to_directory(tmpdir, {"file_ids": ["p1"]})

        assert result["file_urls"]["My Page.html"] == f"{self.BASE}/spaces/ENG/pages/p1/My+Page"

    @pytest.mark.unit
    def test_site_looked_up_once_when_no_response_names_it(self, loader):
        responses = [
            self._page({"webui": "/spaces/ENG/pages/p1/My+Page"}),
            _mock_response({"results": [], "_links": {}}),
            _mock_response({"results": [], "_links": {"base": self.BASE}}),
        ]
        with patch("requests.get", side_effect=responses) as get:
            with tempfile.TemporaryDirectory() as tmpdir:
                result = loader.download_to_directory(tmpdir, {"file_ids": ["p1"]})

        assert result["file_urls"] == {"My Page.html": f"{self.BASE}/spaces/ENG/pages/p1/My+Page"}
        assert get.call_args_list[-1].args[0].endswith("/spaces")

    @pytest.mark.unit
    def test_no_links_without_a_site(self, loader):
        responses = [
            self._page({"webui": "/spaces/ENG/pages/p1/My+Page"}),
            _mock_response({"results": [], "_links": {}}),
            _mock_response({}, status_code=500),
        ]
        with patch("requests.get", side_effect=responses):
            with tempfile.TemporaryDirectory() as tmpdir:
                result = loader.download_to_directory(tmpdir, {"file_ids": ["p1"]})

        assert result["files_downloaded"] == 1
        assert result["file_urls"] == {}


    @pytest.mark.unit
    def test_absolute_links_kept_without_a_site(self, loader):
        responses = [
            self._page({"webui": "https://acme.atlassian.net/wiki/spaces/ENG/pages/p1"}),
            _mock_response({"results": [], "_links": {}}),
        ]
        with patch("requests.get", side_effect=responses) as get:
            with tempfile.TemporaryDirectory() as tmpdir:
                result = loader.download_to_directory(tmpdir, {"file_ids": ["p1"]})

        assert result["file_urls"] == {"My Page.html": "https://acme.atlassian.net/wiki/spaces/ENG/pages/p1"}
        assert get.call_count == 2, "no site lookup when every link is absolute"


class TestDownloadPage:
    pass

    @pytest.mark.unit
    def test_downloads_and_writes_file(self, loader):
        page_data = {
            "id": "p1",
            "title": "My Page",
            "body": {"storage": {"value": "<p>Content here</p>"}},
        }
        with patch("requests.get", return_value=_mock_response(page_data)):
            with tempfile.TemporaryDirectory() as tmpdir:
                result = loader._download_page("p1", tmpdir)
                assert result is True
                # Check file was created
                files = os.listdir(tmpdir)
                assert len(files) == 1
                assert files[0].endswith(".html")

    @pytest.mark.unit
    def test_returns_false_on_http_error(self, loader):
        err_resp = _mock_response({}, status_code=404)
        with patch("requests.get", return_value=err_resp):
            with tempfile.TemporaryDirectory() as tmpdir:
                result = loader._download_page("bad_id", tmpdir)
        assert result is False

    @pytest.mark.unit
    def test_sanitizes_filename(self, loader):
        page_data = {
            "id": "p1",
            "title": "File/With:Special*Chars",
            "body": {"storage": {"value": "content"}},
        }
        with patch("requests.get", return_value=_mock_response(page_data)):
            with tempfile.TemporaryDirectory() as tmpdir:
                loader._download_page("p1", tmpdir)
                files = os.listdir(tmpdir)
                assert len(files) == 1
                # Special chars should be replaced with underscores
                assert "/" not in files[0]
                assert ":" not in files[0]


# ---------------------------------------------------------------------------
# _download_page_attachments
# ---------------------------------------------------------------------------


class TestDownloadPageAttachments:
    pass

    @pytest.mark.unit
    def test_downloads_supported_attachment(self, loader):
        att_data = {
            "results": [
                {
                    "id": "att1",
                    "title": "doc.pdf",
                    "mediaType": "application/pdf",
                    "_links": {"download": "/download/att1"},
                }
            ],
            "_links": {},  # no cursor
        }
        file_content = b"PDF content bytes"
        att_resp = _mock_response(att_data)
        file_resp = MagicMock()
        file_resp.raise_for_status = MagicMock()
        file_resp.iter_content = MagicMock(return_value=[file_content])

        with patch("requests.get", side_effect=[att_resp, file_resp]):
            with tempfile.TemporaryDirectory() as tmpdir:
                count = loader._download_page_attachments("p1", tmpdir)

        assert count == 1

    @pytest.mark.unit
    def test_skips_unsupported_media_type(self, loader):
        att_data = {
            "results": [
                {
                    "id": "att1",
                    "title": "file.xyz",
                    "mediaType": "application/unknown",
                    "_links": {"download": "/download/att1"},
                }
            ],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(att_data)):
            with tempfile.TemporaryDirectory() as tmpdir:
                count = loader._download_page_attachments("p1", tmpdir)

        assert count == 0

    @pytest.mark.unit
    def test_skips_attachment_without_download_link(self, loader):
        att_data = {
            "results": [
                {
                    "id": "att1",
                    "title": "doc.pdf",
                    "mediaType": "application/pdf",
                    "_links": {},  # no download key
                }
            ],
            "_links": {},
        }
        with patch("requests.get", return_value=_mock_response(att_data)):
            with tempfile.TemporaryDirectory() as tmpdir:
                count = loader._download_page_attachments("p1", tmpdir)

        assert count == 0

    @pytest.mark.unit
    def test_paginated_attachments_follows_cursor(self, loader):
        page1 = {
            "results": [
                {
                    "id": "att1",
                    "title": "doc1.pdf",
                    "mediaType": "application/pdf",
                    "_links": {"download": "/d/att1"},
                }
            ],
            "_links": {"next": "/attachments?cursor=page2_cursor"},
        }
        page2 = {
            "results": [
                {
                    "id": "att2",
                    "title": "doc2.pdf",
                    "mediaType": "application/pdf",
                    "_links": {"download": "/d/att2"},
                }
            ],
            "_links": {},  # no more pages
        }
        file_resp1 = MagicMock()
        file_resp1.raise_for_status = MagicMock()
        file_resp1.iter_content = MagicMock(return_value=[b"data1"])
        file_resp2 = MagicMock()
        file_resp2.raise_for_status = MagicMock()
        file_resp2.iter_content = MagicMock(return_value=[b"data2"])

        with patch("requests.get", side_effect=[
            _mock_response(page1), file_resp1,
            _mock_response(page2), file_resp2,
        ]):
            with tempfile.TemporaryDirectory() as tmpdir:
                count = loader._download_page_attachments("p1", tmpdir)

        assert count == 2

    @pytest.mark.unit
    def test_error_during_listing_returns_zero(self, loader):
        err_resp = _mock_response({}, status_code=500)
        with patch("requests.get", return_value=err_resp):
            with tempfile.TemporaryDirectory() as tmpdir:
                count = loader._download_page_attachments("p1", tmpdir)

        assert count == 0


# ---------------------------------------------------------------------------
# _download_space
# ---------------------------------------------------------------------------


class TestDownloadSpace:
    pass

    @pytest.mark.unit
    def test_downloads_all_pages_in_space(self, loader):
        pages_data = {
            "results": [
                {"id": "p1"},
                {"id": "p2"},
            ],
            "_links": {},  # no more pages
        }
        loader._download_page = MagicMock(return_value=True)
        loader._download_page_attachments = MagicMock(return_value=0)

        with patch("requests.get", return_value=_mock_response(pages_data)):
            with tempfile.TemporaryDirectory() as tmpdir:
                count = loader._download_space("space1", tmpdir)

        assert count == 2
        assert loader._download_page.call_count == 2

    @pytest.mark.unit
    def test_follows_pagination_cursor(self, loader):
        page1 = {
            "results": [{"id": "p1"}],
            "_links": {"next": "/spaces/s1/pages?cursor=next_page"},
        }
        page2 = {
            "results": [{"id": "p2"}],
            "_links": {},
        }
        loader._download_page = MagicMock(return_value=True)
        loader._download_page_attachments = MagicMock(return_value=0)

        with patch("requests.get", side_effect=[_mock_response(page1), _mock_response(page2)]):
            with tempfile.TemporaryDirectory() as tmpdir:
                count = loader._download_space("space1", tmpdir)

        assert count == 2

    @pytest.mark.unit
    def test_error_during_listing_breaks_loop(self, loader):
        err_resp = _mock_response({}, status_code=500)
        loader._download_page = MagicMock(return_value=False)

        with patch("requests.get", return_value=err_resp):
            with tempfile.TemporaryDirectory() as tmpdir:
                count = loader._download_space("bad_space", tmpdir)

        assert count == 0


# ---------------------------------------------------------------------------
# _retry_on_auth_failure decorator
# ---------------------------------------------------------------------------


class TestRetryOnAuthFailure:
    pass

    @pytest.mark.unit
    def test_retries_on_401(self, loader):
        """On 401, should refresh token and retry the function."""
        call_count = {"n": 0}

        def flaky_request(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                resp = MagicMock()
                resp.status_code = 401
                err = requests.exceptions.HTTPError(response=resp)
                err.response = resp
                raise err
            # Second call succeeds
            return _mock_response({"results": [], "_links": {}})

        with patch(
            "docsgpt.connectors.service.get_valid_token_info",
            return_value={"access_token": "new_at", "cloud_id": "test_cloud"},
        ) as tokens, patch("requests.get", side_effect=flaky_request):
            loader.load_data({})

        # The rejected token goes to the service, which refreshes under the
        # connection's row lock and stores the rotated refresh token.
        tokens.assert_called_once_with("conn-1", rejected_access_token="test_at")
        assert loader.access_token == "new_at"

    @pytest.mark.unit
    def test_raises_non_auth_http_error(self, loader):
        """Non-401/403 HTTP errors should propagate immediately."""
        resp = MagicMock()
        resp.status_code = 500
        err = requests.exceptions.HTTPError(response=resp)
        err.response = resp

        with patch("requests.get", side_effect=err):
            with pytest.raises(requests.exceptions.HTTPError):
                loader.load_data({})

    @pytest.mark.unit
    def test_raises_when_refresh_fails(self, loader):
        """When refresh itself fails, raise ValueError."""
        resp = MagicMock()
        resp.status_code = 401
        err = requests.exceptions.HTTPError(response=resp)
        err.response = resp

        with patch(
            "docsgpt.connectors.service.get_valid_token_info", side_effect=Exception("refresh failed"),
        ), patch("requests.get", side_effect=err):
            with pytest.raises(ValueError, match="Authentication failed"):
                loader.load_data({})

    @pytest.mark.unit
    def test_retries_on_403(self, loader):
        """403 should also trigger the refresh-and-retry path."""
        call_count = {"n": 0}

        def flaky(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                resp = MagicMock()
                resp.status_code = 403
                err = requests.exceptions.HTTPError(response=resp)
                err.response = resp
                raise err
            return _mock_response({"results": [], "_links": {}})

        with patch(
            "docsgpt.connectors.service.get_valid_token_info",
            return_value={"access_token": "new_at", "cloud_id": "test_cloud"},
        ) as tokens, patch("requests.get", side_effect=flaky):
            loader.load_data({})

        assert tokens.called




class TestListSelection:
    """``list_selection`` reads page and attachment versions without downloading bodies."""

    BASE = "https://api.atlassian.com/ex/confluence/test_cloud/wiki/api/v2"

    def _routes(self):
        return {
            f"{self.BASE}/spaces/S/pages": _mock_response({
                "results": [
                    {"id": "1", "title": "Intro", "version": {"number": 3}, "_links": {"webui": "/p/1"}},
                    {"id": "2", "title": "Guide/Setup", "version": {"number": 1}},
                ],
                "_links": {"base": "https://acme.atlassian.net/wiki"},
            }),
            f"{self.BASE}/pages/1/attachments": _mock_response({"results": [
                {"id": "a1", "title": "spec.pdf", "mediaType": "application/pdf", "version": {"number": 2},
                 "_links": {"download": "/download/a1"}},
                {"id": "a2", "title": "x.bin", "mediaType": "application/octet-stream",
                 "_links": {"download": "/download/a2"}},
            ]}),
            f"{self.BASE}/pages/2/attachments": _mock_response({"results": []}),
        }

    def _get(self, routes, calls, params=None):
        def get(url, **kwargs):
            calls.append(url)
            if params is not None:
                params.append(kwargs.get("params") or {})
            return routes.get(url) or _mock_response({}, 404)

        return get

    @pytest.mark.unit
    def test_lists_pages_and_attachments_with_versions(self, loader):
        calls, params = [], []
        with patch(
            "docsgpt.parser.connectors.confluence.loader.requests.get",
            side_effect=self._get(self._routes(), calls, params),
        ):
            listing = loader.list_selection({"folder_ids": ["S"]})
        assert listing.complete
        assert sorted((e.id, e.path, e.version, e.url) for e in listing.entries) == [
            ("attachment:a1", "spec.pdf", "2", None),
            ("page:1", "Intro.html", "3", "https://acme.atlassian.net/wiki/p/1"),
            ("page:2", "Guide_Setup.html", "1", None),
        ]
        # Listing never asks for page bodies, in the URL or the parameters.
        assert not any("body-format" in str(c) for c in calls)
        assert not any("body-format" in p for p in params)

    @pytest.mark.unit
    def test_incomplete_when_attachments_cannot_be_listed(self, loader):
        routes = self._routes()
        routes[f"{self.BASE}/pages/2/attachments"] = _mock_response({}, 500)
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", side_effect=self._get(routes, [])):
            listing = loader.list_selection({"folder_ids": ["S"]})
        assert not listing.complete

    @pytest.mark.unit
    def test_download_files_fetches_only_the_given_ids(self, loader, tmp_path):
        routes = self._routes()
        attachment = MagicMock(status_code=200)
        attachment.iter_content.return_value = [b"PDF"]
        routes["https://api.atlassian.com/ex/confluence/test_cloud/wiki/download/a1"] = attachment
        calls = []
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", side_effect=self._get(routes, calls)):
            loader.list_selection({"folder_ids": ["S"]})
            calls.clear()
            result = loader.download_files(str(tmp_path), ["attachment:a1"])
        assert calls == ["https://api.atlassian.com/ex/confluence/test_cloud/wiki/download/a1"]
        assert (tmp_path / "spec.pdf").read_bytes() == b"PDF"
        assert result["file_ids"] == {"spec.pdf": "attachment:a1"}


class TestDownloadFilesSafety:
    BASE = TestListSelection.BASE

    def _listed(self, loader):
        routes = TestListSelection()._routes()
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get",
                   side_effect=TestListSelection()._get(routes, [])):
            loader.list_selection({"folder_ids": ["S"]})

    @pytest.mark.unit
    def test_a_page_renamed_since_the_listing_lands_at_its_listed_path(self, loader, tmp_path):
        self._listed(loader)
        page = _mock_response({"id": "1", "title": "Renamed", "body": {"storage": {"value": "<p>hi</p>"}}})
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", return_value=page):
            result = loader.download_files(str(tmp_path), ["page:1"])
        assert (tmp_path / "Intro.html").read_text() == "<p>hi</p>"
        assert not (tmp_path / "Renamed.html").exists()
        assert result["file_ids"] == {"Intro.html": "page:1"}

    @pytest.mark.unit
    def test_a_rejected_token_is_refreshed_once_then_raises(self, loader, tmp_path):
        from docsgpt.parser.connectors.base import ConnectorAuthError

        self._listed(loader)
        loader._refresh_rejected_token = MagicMock(return_value={"access_token": "new"})
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get",
                   return_value=_mock_response({}, 401)):
            with pytest.raises(ConnectorAuthError):
                loader.download_files(str(tmp_path), ["attachment:a1"])
        loader._refresh_rejected_token.assert_called_once()

    @pytest.mark.unit
    def test_a_refreshed_token_carries_on(self, loader, tmp_path):
        self._listed(loader)
        loader._refresh_rejected_token = MagicMock(return_value={"access_token": "new"})
        ok = MagicMock(status_code=200)
        ok.iter_content.return_value = [b"PDF"]
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get",
                   side_effect=[_mock_response({}, 401), ok]):
            result = loader.download_files(str(tmp_path), ["attachment:a1"])
        assert result["failures"] == {} and loader.access_token == "new"


class TestForbiddenItem:
    @pytest.mark.unit
    def test_a_403_fails_that_file_alone(self, loader, tmp_path):
        TestDownloadFilesSafety()._listed(loader)
        loader._refresh_rejected_token = MagicMock()
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get",
                   return_value=_mock_response({}, 403)):
            result = loader.download_files(str(tmp_path), ["attachment:a1"])
        assert result["failures"]["attachment:a1"]["kind"] == "transient"
        loader._refresh_rejected_token.assert_not_called()


class TestForbiddenListing:
    @pytest.mark.unit
    def test_a_forbidden_page_is_left_out_not_fatal(self, loader):
        routes = TestListSelection()._routes()
        routes[f"{TestListSelection.BASE}/pages/2/attachments"] = _mock_response({}, 403)
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get",
                   side_effect=TestListSelection()._get(routes, [])):
            listing = loader.list_selection({"folder_ids": ["S"]})
        assert not listing.complete and listing.unread == 1
        assert "page:1" in listing.by_id()


class TestListingAuth:
    @pytest.mark.unit
    def test_a_token_still_refused_after_the_refresh_is_an_auth_error(self, loader):
        from docsgpt.parser.connectors.base import ConnectorAuthError

        loader._refresh_rejected_token = MagicMock(return_value={"access_token": "new"})
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get",
                   return_value=_mock_response({}, 401)):
            with pytest.raises(ConnectorAuthError):
                loader.list_selection({"file_ids": ["1"]})
        loader._refresh_rejected_token.assert_called_once()

    @pytest.mark.unit
    def test_a_refresh_that_fails_is_an_auth_error(self, loader):
        from docsgpt.parser.connectors.base import ConnectorAuthError

        loader._refresh_rejected_token = MagicMock(side_effect=RuntimeError("revoked"))
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get",
                   return_value=_mock_response({}, 401)):
            with pytest.raises(ConnectorAuthError):
                loader.list_selection({"file_ids": ["1"]})


class TestListSelectionEdges:
    """The listing's other paths: picked pages, paged spaces, and what it can't read."""

    BASE = TestListSelection.BASE

    def _run(self, loader, routes, config, errors=None):
        errors = errors or {}

        def get(url, **kwargs):
            if url in errors:
                raise errors[url]
            cursor = (kwargs.get("params") or {}).get("cursor")
            return routes.get((url, cursor)) or routes.get(url) or _mock_response({}, 404)

        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", side_effect=get):
            return loader.list_selection(config)

    @pytest.mark.unit
    def test_picked_pages_given_as_one_id_and_a_paged_space(self, loader):
        routes = {
            f"{self.BASE}/pages/7": _mock_response({"id": "7", "title": "Seven", "version": {"number": 2},
                                                    "_links": {"webui": "https://acme/p/7"}}),
            f"{self.BASE}/pages/7/attachments": _mock_response({"results": [
                {"id": "x", "title": "x.pdf", "mediaType": "application/pdf",
                 "_links": {"download": "/d/x", "webui": "https://acme/a/x"}},
            ]}),
            (f"{self.BASE}/spaces/S/pages", None): _mock_response({
                "results": [{"id": "8", "title": "Eight"}],
                "_links": {"next": "/wiki/api/v2/spaces/S/pages?cursor=c2"},
            }),
            (f"{self.BASE}/spaces/S/pages", "c2"): _mock_response({"results": [{"id": "9", "title": "Nine"}]}),
            f"{self.BASE}/pages/8/attachments": _mock_response({"results": []}),
            f"{self.BASE}/pages/9/attachments": _mock_response({"results": []}),
        }
        listing = self._run(loader, routes, {"file_ids": "7", "folder_ids": "S"})
        assert listing.complete
        assert sorted(e.id for e in listing.entries) == ["attachment:x", "page:7", "page:8", "page:9"]
        assert listing.by_id()["attachment:x"].url == "https://acme/a/x"

    @pytest.mark.unit
    def test_what_it_cannot_read_is_counted_and_the_rest_listed(self, loader):
        routes = {
            f"{self.BASE}/pages/gone": _mock_response({}, 404),
            f"{self.BASE}/pages/broken": _mock_response({}, 500),
            f"{self.BASE}/spaces/bad/pages": _mock_response({}, 500),
            f"{self.BASE}/pages/ok": _mock_response({"id": "ok", "title": "Ok"}),
        }
        errors = {
            f"{self.BASE}/pages/flaky": requests.exceptions.ConnectionError("reset"),
            f"{self.BASE}/spaces/down/pages": requests.exceptions.ConnectionError("reset"),
            f"{self.BASE}/pages/ok/attachments": requests.exceptions.ConnectionError("reset"),
        }
        listing = self._run(
            loader, routes, {"file_ids": ["gone", "broken", "flaky", "ok"], "folder_ids": ["bad", "down"]}, errors,
        )
        # broken, flaky, ok's attachments, bad and down; a missing page is simply not there.
        assert listing.unread == 5 and not listing.complete
        assert [e.id for e in listing.entries] == ["page:ok"]

    @pytest.mark.unit
    def test_relative_links_take_the_sites_address(self, loader):
        routes = {
            f"{self.BASE}/pages/1": _mock_response({"id": "1", "title": "One", "_links": {"webui": "/spaces/S/1"}}),
            f"{self.BASE}/pages/1/attachments": _mock_response({"results": []}),
            f"{self.BASE}/spaces": _mock_response({"_links": {"base": "https://acme.atlassian.net/wiki"}}),
        }
        listing = self._run(loader, routes, {"file_ids": ["1"]})
        assert listing.by_id()["page:1"].url == "https://acme.atlassian.net/wiki/spaces/S/1"


class TestDownloadFilesEdges:
    @pytest.mark.unit
    def test_an_unlisted_id_and_a_path_outside_the_directory_fail_alone(self, loader, tmp_path):
        from docsgpt.parser.connectors.base import FileEntry

        loader._listed = {"page:evil": FileEntry(id="page:evil", path="../escape.html")}
        result = loader.download_files(str(tmp_path), ["page:evil", "page:unknown"])
        assert result["failures"]["page:evil"]["kind"] == "permanent"
        assert result["failures"]["page:unknown"]["kind"] == "transient"
        assert not (tmp_path.parent / "escape.html").exists()

    @pytest.mark.unit
    def test_a_refresh_that_fails_is_an_auth_error(self, loader, tmp_path):
        from docsgpt.parser.connectors.base import ConnectorAuthError, FileEntry

        loader._listed = {"page:1": FileEntry(id="page:1", path="One.html")}
        loader._refresh_rejected_token = MagicMock(side_effect=RuntimeError("revoked"))
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", return_value=_mock_response({}, 401)):
            with pytest.raises(ConnectorAuthError):
                loader.download_files(str(tmp_path), ["page:1"])


class TestListingFilter:
    """Attachments list their size and type for free, so media and oversized ones are left out before download."""

    BASE = TestListSelection.BASE
    MB = 1024 * 1024

    def _attachments(self):
        return {"results": [
            {"id": "a1", "title": "spec.pdf", "mediaType": "application/pdf", "fileSize": 4096,
             "version": {"number": 2}, "_links": {"download": "/download/a1"}},
            {"id": "a2", "title": "demo.mp4", "mediaType": "video/mp4", "fileSize": 900,
             "_links": {"download": "/download/a2"}},
            {"id": "a3", "title": "scan.pdf", "mediaType": "application/pdf", "fileSize": 60 * self.MB,
             "_links": {"download": "/download/a3"}},
            {"id": "a4", "title": "x.xyz", "mediaType": "application/octet-stream", "fileSize": 5,
             "_links": {"download": "/download/a4"}},
        ], "_links": {}}

    def _routes(self):
        return {
            f"{self.BASE}/pages/1": _mock_response({"id": "1", "title": "Intro", "version": {"number": 3}}),
            f"{self.BASE}/pages/1/attachments": _mock_response(self._attachments()),
        }

    @pytest.mark.unit
    def test_attachments_carry_size_and_mime_type_and_pages_neither(self, loader):
        get = TestListSelection()._get(self._routes(), [])
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", side_effect=get):
            listing = loader.list_selection({"file_ids": ["1"]})
        assert {e.id: (e.size, e.mime_type) for e in listing.entries} == {
            "page:1": (None, None),
            "attachment:a1": (4096, "application/pdf"),
        }

    @pytest.mark.unit
    def test_skipped_attachments_are_counted_by_reason(self, loader):
        get = TestListSelection()._get(self._routes(), [])
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", side_effect=get):
            listing = loader.list_selection({"file_ids": ["1"]})
        assert listing.skipped == {"excluded_type": 1, "file_too_big": 1}

    @pytest.mark.unit
    def test_the_download_leaves_the_same_attachments_out(self, loader, tmp_path):
        routes = self._routes()
        routes[f"{self.BASE}/pages/1"] = _mock_response(
            {"id": "1", "title": "Intro", "body": {"storage": {"value": "<p>hi</p>"}}}
        )
        attachment = MagicMock(status_code=200)
        attachment.iter_content.return_value = [b"PDF"]
        routes["https://api.atlassian.com/ex/confluence/test_cloud/wiki/download/a1"] = attachment
        calls = []
        get = TestListSelection()._get(routes, calls)
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", side_effect=get):
            result = loader.download_to_directory(str(tmp_path), {"file_ids": ["1"]})
        assert sorted(p.name for p in tmp_path.iterdir()) == ["Intro.html", "spec.pdf"]
        assert not any("/download/a2" in c or "/download/a3" in c for c in calls)
        assert result["files_downloaded"] == 2
        assert result["skipped"] == {"excluded_type": 1, "file_too_big": 1}
        assert result["files_skipped"] == 2


class TestListingDeadline:
    @pytest.mark.unit
    def test_a_passed_deadline_stops_the_listing(self, loader):
        import time

        from docsgpt.parser.connectors.base import ListingDeadlineExceeded

        calls = []
        get = TestListSelection()._get(TestListSelection()._routes(), calls)
        loader.listing_deadline = time.monotonic() - 1
        with patch("docsgpt.parser.connectors.confluence.loader.requests.get", side_effect=get):
            with pytest.raises(ListingDeadlineExceeded):
                loader.list_selection({"folder_ids": ["S"]})
            with pytest.raises(ListingDeadlineExceeded):
                loader.list_selection({"file_ids": ["1"]})
        assert calls == []

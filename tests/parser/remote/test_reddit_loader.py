import json
import sys
import types
from unittest.mock import MagicMock, patch

import pytest

from docsgpt.parser.remote.reddit_loader import RedditPostsLoaderRemote


def _post(post_id, title, body):
    post = MagicMock()
    post.id = post_id
    post.title = title
    post.selftext = body
    post.subreddit_name_prefixed = "r/python"
    post.score = 42
    post.url = f"https://reddit.com/{post_id}"
    post.author = "someone"
    return post


def _fake_praw(posts):
    """Install a stub ``praw`` module whose listings yield ``posts``."""
    praw = types.ModuleType("praw")
    reddit = MagicMock()
    listing = MagicMock()
    listing.new.return_value = posts
    listing.hot.return_value = posts
    reddit.subreddit.return_value = listing
    reddit.redditor.return_value = MagicMock(submissions=listing)
    praw.Reddit = MagicMock(return_value=reddit)
    return praw, reddit, listing


BASE_PAYLOAD = {
    "client_id": "cid",
    "client_secret": "csecret",
    "user_agent": "ua",
    "search_queries": ["python"],
}


@pytest.mark.unit
class TestRedditPostsLoaderRemote:
    def test_invalid_json_raises(self):
        with pytest.raises(ValueError, match="Invalid JSON input"):
            RedditPostsLoaderRemote().load_data("not a json")

    def test_missing_required_fields_raises(self):
        with pytest.raises(ValueError, match="Missing required fields") as exc:
            RedditPostsLoaderRemote().load_data(json.dumps({"client_id": "id"}))
        assert "client_secret" in str(exc.value)

    def test_invalid_mode_raises(self):
        payload = {**BASE_PAYLOAD, "mode": "comments"}
        praw, _, _ = _fake_praw([])
        with patch.dict(sys.modules, {"praw": praw}):
            with pytest.raises(ValueError, match="username.*subreddit|subreddit"):
                RedditPostsLoaderRemote().load_data(json.dumps(payload))

    def test_subreddit_mode_returns_documents(self):
        praw, reddit, listing = _fake_praw([_post("p1", "First", "Body one")])
        with patch.dict(sys.modules, {"praw": praw}):
            docs = RedditPostsLoaderRemote().load_data(json.dumps(BASE_PAYLOAD))

        praw.Reddit.assert_called_once_with(
            client_id="cid", client_secret="csecret", user_agent="ua"
        )
        reddit.subreddit.assert_called_with("python")
        # Default categories are new + hot: the post listed in both is one document.
        assert len(docs) == 1
        assert docs[0].text == "Body one"
        assert docs[0].doc_id == "p1"
        assert docs[0].extra_info["title"] == "First"
        assert docs[0].extra_info["source"] == "https://reddit.com/p1"
        assert docs[0].extra_info["post_category"] == "new"

    def test_documents_convert_to_vector_format(self):
        """The remote base class calls to_vector_format on every result."""
        praw, _, _ = _fake_praw([_post("p1", "First", "Body one")])
        with patch.dict(sys.modules, {"praw": praw}):
            docs = RedditPostsLoaderRemote().load_data(json.dumps(BASE_PAYLOAD))
        converted = docs[0].to_vector_format()
        assert converted.page_content == "Body one"
        assert converted.metadata["title"] == "First"

    def test_username_mode_uses_redditor_submissions(self):
        payload = {**BASE_PAYLOAD, "mode": "username", "categories": ["new"]}
        praw, reddit, _ = _fake_praw([_post("p2", "Second", "Body two")])
        with patch.dict(sys.modules, {"praw": praw}):
            docs = RedditPostsLoaderRemote().load_data(json.dumps(payload))

        reddit.redditor.assert_called_with("python")
        assert len(docs) == 1 and docs[0].text == "Body two"

    def test_number_posts_and_categories_are_forwarded(self):
        payload = {**BASE_PAYLOAD, "categories": ["hot"], "number_posts": 3}
        praw, _, listing = _fake_praw([])
        with patch.dict(sys.modules, {"praw": praw}):
            RedditPostsLoaderRemote().load_data(json.dumps(payload))
        listing.hot.assert_called_once_with(limit=3)
        listing.new.assert_not_called()

    def test_connector_form_strings_are_parsed(self):
        """The connector wizard sends every setup field as a string."""
        payload = {**BASE_PAYLOAD, "search_queries": "python, django ,", "number_posts": "5", "categories": ["new"]}
        praw, reddit, listing = _fake_praw([])
        with patch.dict(sys.modules, {"praw": praw}):
            RedditPostsLoaderRemote().load_data(json.dumps(payload))
        assert [c.args[0] for c in reddit.subreddit.call_args_list] == ["python", "django"]
        listing.new.assert_called_with(limit=5)

    def test_non_numeric_number_posts_raises(self):
        payload = {**BASE_PAYLOAD, "number_posts": "ten"}
        praw, _, _ = _fake_praw([])
        with patch.dict(sys.modules, {"praw": praw}):
            with pytest.raises(ValueError, match="number_posts"):
                RedditPostsLoaderRemote().load_data(json.dumps(payload))

    @pytest.mark.parametrize("value", ["0", "-3", 0, ""])
    def test_non_positive_number_posts_uses_default(self, value):
        payload = {**BASE_PAYLOAD, "number_posts": value, "categories": ["new"]}
        praw, _, listing = _fake_praw([])
        with patch.dict(sys.modules, {"praw": praw}):
            RedditPostsLoaderRemote().load_data(json.dumps(payload))
        listing.new.assert_called_once_with(limit=10)


@pytest.mark.unit
class TestRedditPostIdentity:
    """Finding 18: a post is keyed by its id, never by its title."""

    def _load(self, posts, **payload):
        praw, _, _ = _fake_praw(posts)
        with patch.dict(sys.modules, {"praw": praw}):
            return RedditPostsLoaderRemote().load_data(json.dumps({**BASE_PAYLOAD, **payload}))

    def test_two_posts_with_one_title_stay_two_documents(self):
        docs = self._load([_post("abc1", "Weekly thread", "One"), _post("abc2", "Weekly thread", "Two")],
                          categories=["new"])

        assert [d.extra_info["doc_key"] for d in docs] == ["reddit:abc1", "reddit:abc2"]
        assert [d.extra_info["file_path"] for d in docs] == ["Weekly thread (abc1).md", "Weekly thread (abc2).md"]
        assert [d.extra_info["url"] for d in docs] == ["https://reddit.com/abc1", "https://reddit.com/abc2"]
        # The title is the post's, as it was.
        assert {d.extra_info["title"] for d in docs} == {"Weekly thread"}

    def test_a_slash_in_a_title_makes_no_folder(self):
        [doc] = self._load([_post("q9", "A/B testing: why/how", "Body")], categories=["new"])

        assert "/" not in doc.extra_info["file_path"]
        assert doc.extra_info["title"] == "A/B testing: why/how"

    def test_a_post_listed_in_two_categories_is_one_document(self):
        docs = self._load([_post("p1", "First", "Body one")])

        assert [d.extra_info["doc_key"] for d in docs] == ["reddit:p1"]
        assert docs[0].extra_info["post_category"] == "new"


@pytest.mark.unit
class TestRedditFacts:
    """M04: a post's permalink, linked article, author and times; score and comments stay volatile."""

    def test_a_link_post_keeps_its_permalink_and_the_address_it_links_to(self):
        from types import SimpleNamespace

        from docsgpt.parser.remote.reddit_loader import RedditPostsLoaderRemote

        post = SimpleNamespace(
            id="abc1", title="A great article", selftext="", subreddit_name_prefixed="r/docs", score=5,
            num_comments=3, url="https://blog.example.com/article", permalink="/r/docs/comments/abc1/a_great/",
            author=SimpleNamespace(name="ada"), created_utc=1704164645.0, edited=1704168245.0,
        )
        (doc,) = RedditPostsLoaderRemote._posts_to_documents([post], "new")

        permalink = "https://www.reddit.com/r/docs/comments/abc1/a_great/"
        assert (doc.extra_info["url"], doc.extra_info["source"]) == (permalink, permalink)
        assert doc.extra_info["origin"] == {"linked_url": "https://blog.example.com/article"}
        assert doc.extra_info["author"] == "ada"
        assert doc.extra_info["upstream_id"] == "abc1"
        assert doc.extra_info["origin_created_at"] == "2024-01-02T03:04:05+00:00"
        assert doc.extra_info["origin_modified_at"] == "2024-01-02T04:04:05+00:00"
        assert (doc.extra_info["post_score"], doc.extra_info["post_num_comments"]) == (5, 3)

    def test_a_self_post_links_to_itself_and_a_deleted_author_is_no_name(self):
        from types import SimpleNamespace

        from docsgpt.parser.remote.reddit_loader import RedditPostsLoaderRemote

        permalink = "https://www.reddit.com/r/docs/comments/abc2/notes/"
        post = SimpleNamespace(
            id="abc2", title="Notes", selftext="Body", subreddit_name_prefixed="r/docs", score=1,
            url=permalink, permalink="/r/docs/comments/abc2/notes/", author=None, created_utc=0, edited=False,
        )
        (doc,) = RedditPostsLoaderRemote._posts_to_documents([post], "new")

        assert doc.extra_info["url"] == permalink
        assert "origin" not in doc.extra_info and "author" not in doc.extra_info
        assert "origin_modified_at" not in doc.extra_info

import json
from typing import Any, Iterable, List, Optional

from docsgpt.parser.remote.base import BaseRemote, tree_segment
from docsgpt.parser.remote.remote_documents import remote_identity
from docsgpt.parser.schema.base import Document
from docsgpt.storage.db.document_identity import document_facts, reddit_key

REQUIRED_FIELDS = ["client_id", "client_secret", "user_agent", "search_queries"]
REDDIT_ORIGIN = "https://www.reddit.com"


def _permalink(post: Any) -> Optional[str]:
    """The post's own address on Reddit (praw's ``permalink`` is a path), or ``None`` when praw gave none."""
    path = getattr(post, "permalink", None)
    if not isinstance(path, str) or not path.strip():
        return None
    path = path.strip()
    return path if path.startswith(("https://", "http://")) else f"{REDDIT_ORIGIN}/{path.lstrip('/')}"


def _author(post: Any) -> Optional[str]:
    """The post's author's name; ``None`` for a deleted account (praw gives no ``Redditor``)."""
    author = getattr(post, "author", None)
    name = getattr(author, "name", author)
    return name if isinstance(name, str) and name.strip() else None


def _edited(post: Any) -> Any:
    """When the post was last edited (seconds since the epoch), or ``None``: praw's ``edited`` is ``False`` until then."""
    edited = getattr(post, "edited", None)
    return edited if isinstance(edited, (int, float)) and not isinstance(edited, bool) else None


class RedditPostsLoaderRemote(BaseRemote):
    """Load Reddit posts through praw.

    Create an app at https://www.reddit.com/prefs/apps/ to obtain the
    ``client_id`` and ``client_secret``.
    """

    def load_data(self, inputs) -> List[Document]:
        """Load posts for every configured subreddit or user.

        Args:
            inputs: JSON string holding the praw credentials plus
                ``search_queries`` (a list, or a comma-separated string),
                and optionally ``mode`` (``subreddit``/``username``),
                ``categories`` and ``number_posts``.

        Returns:
            One document per post, carrying the post body as text; a post
            listed under several queries or categories is one document, from
            the first listing that had it.
        """
        try:
            data = json.loads(inputs)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON input: {e}")

        missing_fields = [field for field in REQUIRED_FIELDS if field not in data]
        if missing_fields:
            raise ValueError(f"Missing required fields: {', '.join(missing_fields)}")

        mode = data.get("mode", "subreddit")
        if mode not in ("subreddit", "username"):
            raise ValueError(
                "mode not correct, please enter 'username' or 'subreddit' as mode"
            )
        categories = data.get("categories", ["new", "hot"])
        search_queries = data.get("search_queries")
        if isinstance(search_queries, str):
            # The connector form sends one comma-separated string.
            search_queries = [q.strip() for q in search_queries.split(",") if q.strip()]
        try:
            number_posts = int(data.get("number_posts") or 10)
        except (TypeError, ValueError) as exc:
            raise ValueError("number_posts must be a whole number") from exc
        if number_posts < 1:
            # Zero or a negative count means "not set", as an empty field does.
            number_posts = 10

        import praw

        reddit = praw.Reddit(
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            user_agent=data.get("user_agent"),
        )

        documents: List[Document] = []
        seen = set()
        for search_query in search_queries:
            for category in categories:
                if mode == "subreddit":
                    listing = reddit.subreddit(search_query)
                else:
                    listing = reddit.redditor(search_query).submissions
                for document in self._posts_to_documents(getattr(listing, category)(limit=number_posts), category):
                    if document.doc_id in seen:
                        continue
                    seen.add(document.doc_id)
                    documents.append(document)
        return documents

    @staticmethod
    def _posts_to_documents(posts: Iterable[Any], category: str) -> List[Document]:
        """Convert praw submissions into documents.

        A post is keyed ``reddit:<id>`` and filed in the tree under its title
        and id (finding 18): two posts with one title are two files, and a
        ``/`` in a title makes no folder. Its link is its permalink: a link
        post's ``url`` is the article it links to, kept apart as
        ``origin.linked_url`` (M04), with its author and its created and
        edited times. Its score and comment count move on their own, so they
        stay out of the stable facts.
        """
        documents = []
        for post in posts:
            link = _permalink(post) or post.url
            linked = post.url if isinstance(post.url, str) and post.url and post.url != link else None
            comments = getattr(post, "num_comments", None)
            documents.append(
                Document(
                    text=post.selftext,
                    doc_id=post.id,
                    extra_info={
                        "post_subreddit": post.subreddit_name_prefixed,
                        "post_category": category,
                        "title": post.title,
                        "post_score": post.score,
                        "post_id": post.id,
                        "source": link,
                        "post_author": str(post.author),
                        # Volatile, like the score: in neither change hash.
                        **({"post_num_comments": comments} if isinstance(comments, int) else {}),
                        "file_path": f"{tree_segment(str(post.title or ''), 'Post')} ({post.id}).md",
                        **remote_identity(reddit_key, post.id, url=link),
                        **document_facts(
                            upstream_id=post.id,
                            author=_author(post),
                            origin_created_at=getattr(post, "created_utc", None),
                            origin_modified_at=_edited(post),
                            origin={"linked_url": linked},
                        ),
                    },
                )
            )
        return documents

import subprocess
import sys
from unittest.mock import patch

import pytest

from docsgpt.vectorstore.vector_creator import VectorCreator


@pytest.mark.unit
class TestVectorCreator:
    def test_registered_vectorstores(self):
        assert set(VectorCreator.vectorstores) == {
            "faiss", "elasticsearch", "mongodb", "qdrant", "milvus", "pgvector", "oceanbase",
        }

    def test_every_registered_path_imports_a_store(self):
        from docsgpt.vectorstore.base import BaseVectorStore

        for name in VectorCreator.vectorstores:
            assert issubclass(VectorCreator.store_class(name), BaseVectorStore)

    def test_store_class_unknown_raises(self):
        with pytest.raises(ValueError):
            VectorCreator.store_class("nope")
        assert VectorCreator.capabilities("") == frozenset()
        assert VectorCreator.tier("nope") is None

    def test_create_vectorstore_invalid_type(self):
        with pytest.raises(ValueError, match="No vectorstore class found for type"):
            VectorCreator.create_vectorstore("nonexistent")

    def test_create_vectorstore_case_insensitive(self):
        with patch.object(
            VectorCreator.store_class("faiss"), "__init__", return_value=None
        ) as mock_init:
            mock_init.return_value = None
            VectorCreator.create_vectorstore("FAISS", source_id="test", embeddings_key="key")
            mock_init.assert_called_once_with(source_id="test", embeddings_key="key")

    def test_create_vectorstore_passes_args(self):
        with patch.dict(sys.modules, {"pymongo": object()}), patch.object(
            VectorCreator.store_class("mongodb"), "__init__", return_value=None
        ) as mock_init:
            VectorCreator.create_vectorstore(
                "mongodb", source_id="src1", embeddings_key="ek", database="mydb"
            )
            mock_init.assert_called_once_with(
                source_id="src1", embeddings_key="ek", database="mydb"
            )

    @pytest.mark.parametrize(
        "name, module",
        [("elasticsearch", "elasticsearch"), ("mongodb", "pymongo"), ("milvus", "pymilvus"), ("oceanbase", "pyobvector")],
    )
    def test_a_missing_extra_raises_the_install_hint(self, name, module):
        store_class = VectorCreator.store_class(name)
        with patch.dict(sys.modules, {module: None}), patch.object(
            store_class, "__init__", return_value=None
        ) as mock_init:
            with pytest.raises(ImportError) as excinfo:
                VectorCreator.create_vectorstore(name, source_id="s")
        message = str(excinfo.value)
        assert f"'{name}' extra" in message
        assert f"uv sync --extra {name}" in message
        assert f"VECTOR_STORE={name}" in message
        mock_init.assert_not_called()


@pytest.mark.unit
def test_importing_the_creator_loads_no_store_and_a_store_loads_alone():
    """No store module, nor any store client, is imported until a store is asked for."""
    code = (
        "import sys\n"
        "from docsgpt.vectorstore.vector_creator import VectorCreator\n"
        "stores = ['faiss', 'elasticsearch', 'mongodb', 'qdrant', 'milvus', 'pgvector', 'oceanbase']\n"
        "loaded = [s for s in stores if 'docsgpt.vectorstore.' + s in sys.modules]\n"
        "assert not loaded, loaded\n"
        "for client in ('elasticsearch', 'pymongo', 'pymilvus', 'pyobvector'):\n"
        "    assert client not in sys.modules, client\n"
        "VectorCreator.store_class('elasticsearch')\n"
        "loaded = [s for s in stores if 'docsgpt.vectorstore.' + s in sys.modules]\n"
        "assert loaded == ['elasticsearch'], loaded\n"
        "assert 'elasticsearch' not in sys.modules\n"
        "VectorCreator.store_class('oceanbase')\n"
        "assert 'pyobvector' not in sys.modules\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr

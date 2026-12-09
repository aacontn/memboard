import os

# Unit tests never write search indexes into the real user's config folder.
os.environ.setdefault("MEMBOARD_NO_INDEX", "1")

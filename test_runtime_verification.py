
import ast
import json
from pathlib import Path

from app.runtime_verification import verify_frontend_build


source = Path("test_daytona_vue.py").read_text(encoding="utf-8")
tree = ast.parse(source)

files = None

for node in tree.body:
    if isinstance(node, ast.Assign):
        if any(
            isinstance(target, ast.Name) and target.id == "files"
            for target in node.targets
        ):
            files = ast.literal_eval(node.value)
            break

if files is None:
    raise RuntimeError("Could not find test project files")

# Deliberately introduce a Vue compilation error.
for file in files:
    if file["path"] == "frontend/src/App.vue":
        file["content"] = """
<template>
  <main>
    <h1>Broken Site-Studio Component</h1>
    <p>{{ message </p>
  </main>
</template>
"""
        break

print("Testing broken Vue application...")

result = verify_frontend_build(files)

print(json.dumps(result, indent=2))

assert result["passed"] is False, (
    "Broken application incorrectly passed verification"
)

assert any(
    check["name"] == "frontend_build" and not check["passed"]
    for check in result["checks"]
), "Expected a failed frontend_build check"

print("Broken application correctly rejected!")

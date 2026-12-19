
from app.sandbox import sandbox_session

files = [
    {
        "path": "frontend/src/App.vue",
        "content": (
            "<template>\n"
            "  <h1>Hello from Site-Studio!</h1>\n"
            "</template>\n"
        ),
    }
]

print("Starting Daytona upload test...")

with sandbox_session() as runner:
    count = runner.upload_project(files)
    print(f"Uploaded {count} file(s)")

    root = runner.sandbox.get_work_dir().rstrip("/")
    path = f"{root}/site-studio/frontend/src/App.vue"

    output = runner.execute(f"cat {path}")
    print("File contents:")
    print(output)

print("Sandbox cleanup completed")
print("Upload test passed!")

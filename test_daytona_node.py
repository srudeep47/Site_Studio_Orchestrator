
from app.sandbox import sandbox_session

print("Checking Daytona build environment...")

with sandbox_session() as runner:
    print("Node.js version:")
    print(runner.execute("node --version"))

    print("npm version:")
    print(runner.execute("npm --version"))

print("Sandbox cleanup completed.")


from app.sandbox import sandbox_session

print("Starting Site-Studio sandbox test...")

try:
    with sandbox_session() as sandbox:
        print("Sandbox created successfully")

        output = sandbox.execute(
            "echo Site-Studio adapter working"
        )

        print("Command output:", output)

    print("Sandbox cleanup completed")
    print("Test passed!")

except Exception as error:
    print("Test failed:", error)
    raise

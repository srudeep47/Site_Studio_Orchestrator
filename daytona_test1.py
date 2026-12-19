
from pathlib import Path

from dotenv import load_dotenv
from daytona import Daytona

# Pass an explicit path: bare load_dotenv() uses stack inspection and fails
# when this snippet is piped to `python -` (no __file__ for find_dotenv()).
load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")

client = Daytona()
sandbox = None

try:
    print("Creating Daytona sandbox...")
    sandbox = client.create()

    print("Sandbox created successfully!")
    print("Sandbox ID:", sandbox.id)

    result = sandbox.process.exec("echo Hello from Site-Studio")
    print("Command output:", result.result)

finally:
    if sandbox is not None:
        print("Deleting test sandbox...")
        client.delete(sandbox)
        print("Cleanup complete.")

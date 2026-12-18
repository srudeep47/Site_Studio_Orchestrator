import requests

response = requests.post(
    "http://localhost:11434/api/chat",
    json={
        "model": "qwen3.5:9b",
        "messages": [
            {"role": "system", "content": "You are a helpful assistant. You don't need to give any explainations to the user at the end of your response, just give the answer."},
            {"role": "user", "content": "Write a Python function to check if a number is prime or not."}
        ],
        "stream": False
    }
)

print(response.json()["message"]["content"])

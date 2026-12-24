# list_gemini_models.py

from google import genai
from dotenv import load_dotenv
import os

load_dotenv()

# Configure with your API key
api_key = os.getenv("GEMINI_API_KEY")
client = genai.Client(api_key=api_key)

print("Available Gemini Models:\n")
print("-" * 60)

for model in client.models.list():
    if 'generateContent' in (model.supported_actions or []):
        print(f"Model: {model.name}")
        print(f"  Display Name: {model.display_name}")
        print(f"  Description: {model.description}")
        print(f"  Supported methods: {model.supported_actions}")
        print("-" * 60)
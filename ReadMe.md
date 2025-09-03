# goResearchForMe

A simple agent that generates research reports about people using web search and AI analysis.

## Setup

1. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

2. **Set up environment variables**:
   Create a `.env` file in the project root with your API keys:
   ```bash
   GOOGLE_CSE_KEY=your_google_custom_search_api_key
   GOOGLE_CSE_CX=your_custom_search_engine_id
   GOOGLE_GEMINI_API_KEY=your_gemini_api_key
   ```

## Running the App

1. **Start the server**:
   ```bash
   uvicorn app:app --host 127.0.0.1 --port 5057 --env-file .env
   ```

2. **Open in browser**:
   Visit http://127.0.0.1:5057

3. **Generate reports**:
   - Enter a person's full name (e.g., "Barack Obama")
   - Click "Generate"
   - Wait for the AI to research and compile a report

## Features

- Searches multiple sources for comprehensive information
- Uses AI to synthesize findings into readable reports
- Avoids social media and blocked sites for quality content
- Tracks usage statistics (LLM calls, sources reviewed)

## API Keys Required

- **Google Custom Search API**: For web search functionality
- **Gemini API**: For AI-powered report generation

Both have free tiers to get started.
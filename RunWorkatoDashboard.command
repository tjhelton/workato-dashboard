#!/bin/zsh
cd "$(dirname "$0")"

export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

# Create venv on first run
if [ ! -f "venv/bin/activate" ]; then
  echo "Setting up virtual environment..."
  python3 -m venv venv
fi

source venv/bin/activate
pip install -r requirements.txt -q

# Open browser after a short delay to let Flask start
(sleep 1.5 && open http://127.0.0.1:5000) &

python app.py

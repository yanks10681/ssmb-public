#!/usr/bin/env bash
set -e

pip install -r requirements.txt

cd dashboard
npm install
npm run build

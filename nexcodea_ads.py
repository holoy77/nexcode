name: NexCodea Auto Ads

on:
  schedule:
    # 北京时间 08:17 和 20:17 (UTC 00:17, 12:17)
    - cron: "17 0,12 * * *"
  workflow_dispatch:

jobs:
  run-ads:
    runs-on: ubuntu-latest
    timeout-minutes: 50

    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Restore saved cookies
        uses: actions/cache/restore@v4
        with:
          path: cookies.json
          key: nexcodea-cookies-${{ github.run_id }}
          restore-keys: |
            nexcodea-cookies-

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install sing-box
        run: |
          SB_VER=$(curl -s https://api.github.com/repos/SagerNet/sing-box/releases/latest | grep -Po '"tag_name": "v\K[^"]*')
          curl -fsSL "https://github.com/SagerNet/sing-box/releases/download/v${SB_VER}/sing-box-${SB_VER}-linux-amd64.tar.gz" -o sing-box.tar.gz
          tar -xzf sing-box.tar.gz
          sudo mv sing-box-${SB_VER}-linux-amd64/sing-box /usr/local/bin/sing-box
          sudo chmod +x /usr/local/bin/sing-box
          sing-box version

      - name: Install dependencies
        run: |
          sudo apt-get update
          sudo apt-get install -y xvfb
          pip install --upgrade pip seleniumbase

      - name: Run NexCodea ads script
        env:
          HY2_URL: ${{ secrets.HY2_URL }}
          NEXCODEA_COOKIE: ${{ secrets.NEXCODEA_COOKIE }}
          NEXCODEA_EMAIL: ${{ secrets.NEXCODEA_EMAIL }}
          NEXCODEA_PASSWORD: ${{ secrets.NEXCODEA_PASSWORD }}
          TG_BOT_TOKEN: ${{ secrets.TG_BOT_TOKEN }}
          TG_CHAT_ID: ${{ secrets.TG_CHAT_ID }}
        run: python nexcodea_ads.py

      - name: Save updated cookies
        if: always() && hashFiles('cookies.json') != ''
        uses: actions/cache/save@v4
        with:
          path: cookies.json
          key: nexcodea-cookies-${{ github.run_id }}

      - name: Upload debug screenshots
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: nexcodea-screenshots
          path: screenshots/
          if-no-files-found: ignore

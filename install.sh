#!/usr/bin/env bash
# =====================================================================
#  تثبيت بوت الليستنج على سيرفر Ubuntu (DigitalOcean) — أمر واحد:
#      sudo bash install.sh
#  بيسألك على المفاتيح ويشغّل البوت كخدمة تفضل شغالة 24 ساعة.
# =====================================================================
set -euo pipefail

APP_DIR=/opt/amazon-listing-bot
REPO_URL="${REPO_URL:-https://github.com/ahmedhussin1570-design/amazon-listing-bot.git}"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo /tmp)"
PORT=8080

if [[ $EUID -ne 0 ]]; then echo "شغّله بـ sudo:  sudo bash install.sh"; exit 1; fi

echo "==> 1/6 تثبيت المتطلبات"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip curl git >/dev/null

echo "==> 2/6 ذاكرة إضافية (swap) لو الرام قليلة"
MEM_MB=$(awk '/MemTotal/{print int($2/1024)}' /proc/meminfo)
if [[ $MEM_MB -lt 2000 && ! -f /swapfile ]]; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
  echo "    اتعمل swap 2GB"
fi

echo "==> 3/6 نسخ الملفات إلى $APP_DIR"
mkdir -p "$APP_DIR"
if [[ ! -f "$SRC_DIR/bot.py" ]]; then
  # التثبيت بأمر واحد (curl | bash): نسحب الكود من GitHub
  if [[ -d "$APP_DIR/.git" ]]; then
    # تحديث لآخر نسخة (المفاتيح في .env وقاعدة البيانات في data/ مش بيتلمسوا)
    git -C "$APP_DIR" fetch -q origin main && git -C "$APP_DIR" reset -q --hard origin/main
  else
    [[ -f "$APP_DIR/.env" ]] && cp "$APP_DIR/.env" /tmp/amazon-bot.env.bak
    [[ -d "$APP_DIR/data" ]] && rm -rf /tmp/amazon-bot.data.bak && cp -r "$APP_DIR/data" /tmp/amazon-bot.data.bak
    rm -rf "$APP_DIR" && git clone -q "$REPO_URL" "$APP_DIR"
    [[ -f /tmp/amazon-bot.env.bak ]] && mv /tmp/amazon-bot.env.bak "$APP_DIR/.env"
    [[ -d /tmp/amazon-bot.data.bak ]] && mv /tmp/amazon-bot.data.bak "$APP_DIR/data"
  fi
elif [[ "$SRC_DIR" != "$APP_DIR" ]]; then
  cp -r "$SRC_DIR"/. "$APP_DIR"/
  rm -rf "$APP_DIR/.venv" "$APP_DIR"/*.zip
fi
cd "$APP_DIR"

echo "==> 4/6 تثبيت مكتبات Python (بياخد كام دقيقة)"
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
echo "    تحميل موديل شيل الخلفية..."
.venv/bin/python -c "from rembg import new_session; new_session('isnet-general-use')" >/dev/null 2>&1 || true

echo "==> 5/6 المفاتيح"
ask() {  # ask VAR "السؤال" secret(0/1) default
  local var=$1 prompt=$2 secret=${3:-0} def=${4:-} val=""
  local cur; cur=$(grep -E "^$var=" .env 2>/dev/null | cut -d= -f2- || true)
  [[ -n "$cur" ]] && def=$cur
  if [[ $secret == 1 ]]; then
    read -r -s -p "$prompt ${def:+[موجود — Enter للإبقاء]}: " val < /dev/tty; echo
  else
    read -r -p "$prompt ${def:+[$def]}: " val < /dev/tty
  fi
  val=${val:-$def}
  sed -i "/^$var=/d" .env 2>/dev/null || true
  echo "$var=$val" >> .env
}
touch .env && chmod 600 .env

ask TELEGRAM_BOT_TOKEN   "توكن البوت من @BotFather" 1
ask TELEGRAM_OWNER_ID    "الـ ID بتاعك من @userinfobot"
ask GEMINI_API_KEY       "مفتاح Gemini من aistudio.google.com" 1
echo "--- مفاتيح أمازون (لو لسه مش جاهزة دوس Enter، والبوت هيشتغل في وضع التجربة) ---"
ask AMAZON_SELLER_ID     "Merchant Token"
ask LWA_CLIENT_ID        "LWA Client ID"
ask LWA_CLIENT_SECRET    "LWA Client Secret" 1
ask LWA_REFRESH_TOKEN    "LWA Refresh Token" 1
echo "--- اختياري: Claude بدل Gemini (Enter للتخطي) ---"
ask ANTHROPIC_API_KEY    "مفتاح Claude" 1

PUBLIC_IP=$(curl -s --max-time 3 http://169.254.169.254/metadata/v1/interfaces/public/0/ipv4/address || curl -s --max-time 5 https://api.ipify.org || echo "")
sed -i '/^PUBLIC_BASE_URL=/d;/^IMAGE_SERVER_PORT=/d;/^DRY_RUN=/d' .env
echo "PUBLIC_BASE_URL=http://$PUBLIC_IP:$PORT" >> .env
echo "IMAGE_SERVER_PORT=$PORT" >> .env
if grep -qE '^LWA_REFRESH_TOKEN=.+' .env && grep -qE '^AMAZON_SELLER_ID=.+' .env; then
  echo "DRY_RUN=0" >> .env; MODE="رفع حقيقي على أمازون"
else
  echo "DRY_RUN=1" >> .env; MODE="وضع التجربة (من غير رفع)"
fi

if command -v ufw >/dev/null && ufw status | grep -q active; then ufw allow $PORT/tcp >/dev/null; fi

echo "==> 6/6 تشغيل البوت كخدمة"
sed "s#/opt/amazon-listing-bot#$APP_DIR#g" amazon-bot.service > /etc/systemd/system/amazon-bot.service
systemctl daemon-reload
systemctl enable --now amazon-bot >/dev/null
systemctl restart amazon-bot
sleep 4
if systemctl is-active --quiet amazon-bot; then
  echo ""
  echo "✅ البوت شغال — $MODE"
  echo "   افتح البوت في تليجرام واكتب /start"
  echo "   اللوج:        journalctl -u amazon-bot -f"
  echo "   تعديل مفاتيح: sudo bash $APP_DIR/install.sh"
else
  echo "❌ البوت ماشتغلش. آخر رسائل:"; journalctl -u amazon-bot -n 30 --no-pager
fi

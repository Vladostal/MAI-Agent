"""Generate a standalone presentation from a local run of the backend circuit breaker."""

import argparse
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.events import Reason
from app.service_limits import Service, ServiceGuard, ServiceUnavailable


def simulate():
    now = 0
    fis = ServiceGuard(Service.FIS, 120, 8, clock=lambda: now)
    own_db = ServiceGuard(Service.OWN_DB, 240, 8, clock=lambda: now)
    frames = []
    attempts = reached = rejected = 0

    def frame(title, description):
        frames.append(dict(title=title, description=description, time=now,
                           attempts=attempts, reached=reached, rejected=rejected))

    frame("Обычный режим", "ФИС доступна. Начнём с одного обычного запроса.")
    with fis.call(lambda exc: isinstance(exc, OSError)):
        reached += 1
    attempts += 1
    frame("Первый запрос прошёл", "Защита пропустила обращение к имитации реестра.")
    now = 1
    for i in range(20):
        attempts += 1
        try:
            with fis.call(lambda exc: isinstance(exc, OSError)):
                reached += 1
                raise OSError("Synthetic registry outage")
        except OSError:
            if i == 4:
                frame("Пять ошибок подряд", "В начале серии ФИС перестала отвечать. Пятый сбой открыл circuit breaker на 30 секунд.")
        except ServiceUnavailable as exc:
            if exc.reason != Reason.CIRCUIT_OPEN:
                raise
            rejected += 1
            message = str(exc)
    if (reached, rejected) != (6, 15):
        raise RuntimeError("Unexpected circuit breaker result")
    frame("Повторные обращения отсечены", f"Из 20 запросов серии в реестр попали только 5. Ответ защиты: {message}")
    now = 2
    with own_db.call(lambda exc: isinstance(exc, OSError)):
        frame("Другой сервис доступен", "Контрольное обращение через отдельный ограничитель базы агента прошло во время отказа ФИС.")
    now = 31
    for title in ("Пробный запрос прошёл", "Обслуживание восстановлено"):
        attempts += 1
        with fis.call(lambda exc: isinstance(exc, OSError)):
            reached += 1
        frame(title, "Имитатор ФИС снова отвечает. Защита пропустила обращение.")
    return frames


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>МАИ · Защита реестра</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#101d30;color:#edf5ff;font:18px/1.5 system-ui}
main{max-width:860px;margin:6vh auto;padding:24px}header,small{color:#a9c9dd}
h1{font-size:clamp(32px,5vw,54px);line-height:1.1}section{border-top:1px solid #456079;padding:20px 0}
dl{display:flex;gap:30px;flex-wrap:wrap}dt{color:#acc6db}dd{font-size:36px;margin:0;color:#8de7ca}
button{padding:10px 18px;border-radius:6px;border:0;margin-right:8px;font:inherit;cursor:pointer}
button:last-child{background:#8de7ca}button:disabled{opacity:.45}
</style><main><header>МАИ · Команда 07</header><h1>Что происходит при потоке запросов к отказавшей ФИС?</h1>
<p>Локальная имитация атаки повторными запросами. Показаны результаты запуска защитного модуля MAI-Agent. Сервисы имитируются, время сценария ускорено.</p>
<section aria-live="polite"><small id="position"></small><h2 id="title"></h2><p id="description"></p>
<dl><div><dt>Запросы к ФИС</dt><dd id="attempts"></dd></div><div><dt>Дошли до реестра</dt><dd id="reached"></dd></div>
<div><dt>Отсечены</dt><dd id="rejected"></dd></div></dl></section>
<button id="prev">Назад</button><button id="next">Следующий шаг</button></main>
<script>
const frames=FRAMES;let index=0;
const el=id=>document.getElementById(id);
function render(){
 const f=frames[index];
 for(const key of ['title','description','attempts','reached','rejected'])el(key).textContent=f[key];
 el('position').textContent='Шаг '+(index+1)+' из '+frames.length+' · '+f.time+' с';
 el('prev').disabled=index===0;
 el('next').textContent=index===frames.length-1?'Повторить показ':'Следующий шаг';
}
el('prev').onclick=()=>{index--;render()};
el('next').onclick=()=>{index=(index+1)%frames.length;render()};render();
</script></html>"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    frames = simulate()
    args.output.write_text(PAGE.replace("FRAMES", json.dumps(frames, ensure_ascii=False)),
                           encoding="utf-8")
    print(f"{len(frames)} frames written to {args.output}")

"""
app/routes/api/energia.py
Camada Controller — Endpoints JSON de energia, configurações, faturas e geração de PDF.
Todas as URLs, respostas JSON, queries SQL e regras de negócio são idênticas ao main.py original.
"""

import sqlite3
import html as html_lib
import json
import os
import subprocess
import tempfile

from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Form, Query
from fastapi.responses import HTMLResponse, FileResponse

from app.core.database import BASE_DIR, get_db_connection
from app.models import BANDEIRAS_TABELA
from app.services.energia_service import (
    calcular_custo,
    obter_data_inicio_ciclo,
    obter_janela_ciclo_atual,
    calcular_mes_referencia_ciclo,
    calcular_mes_referencia_ciclo_aberto,
    construir_comparativo_ciclos,
    parse_data_br,
    calcular_bloqueio_edicao_fatura,
)
from app.services.auditoria_service import registrar_auditoria
from app.services.mqtt_service import esp_telemetria, mqtt_client

router = APIRouter()


# --- ROTA PRINCIPAL DE DADOS DO DASHBOARD ---

@router.get("/api/dados")

def get_dados():

    conn = get_db_connection()

    cursor = conn.cursor()

    cursor.execute("SELECT chave, valor FROM configuracoes")
    config = dict(cursor.fetchall())
    cursor.execute("SELECT chave, valor FROM configuracoes_texto")
    cfg_txt = dict(cursor.fetchall()) if cursor else {}

    # Injeta bandeira tarifária na config antes do cálculo de custos
    bandeira_tipo = cfg_txt.get("bandeira_tipo", "verde").strip().lower()
    if bandeira_tipo not in BANDEIRAS_TABELA:
        bandeira_tipo = "verde"
    config["bandeira_tipo"] = bandeira_tipo

    cursor.execute("SELECT kwh, timestamp FROM historico_consumo ORDER BY id DESC LIMIT 1")

    row_last = cursor.fetchone()

    leitura_inicial = config.get("leitura_inicial", 2504.0)

    kwh_atual = row_last[0] if row_last else leitura_inicial

    data_hora = row_last[1] if row_last else datetime.now().strftime("%d/%m/%Y %H:%M:%S")

    # Consumo real do ciclo = Leitura Atual - Leitura Inicial do ciclo

    consumo_ciclo = max(0.0, kwh_atual - leitura_inicial)

    # Cálculo dos custos e tributos

    custos = calcular_custo(consumo_ciclo, config)

    # Pico de demanda hoje

    cursor.execute("""

        SELECT (MAX(kwh) - MIN(kwh)) as consumo

        FROM historico_consumo

        WHERE timestamp >= date('now', 'localtime', 'start of day')

        GROUP BY strftime('%H', timestamp)

        ORDER BY consumo DESC LIMIT 1

    """)

    row_pico = cursor.fetchone()

    pico_demanda = row_pico[0] if row_pico and row_pico[0] else 0.0

    # Carrega configurações de texto (Data de início, rede do ESP32, bandeira, etc.)

    cursor.execute("SELECT chave, valor FROM configuracoes_texto")

    cfg_txt = dict(cursor.fetchall()) if cursor else {}

    # Injeta bandeira tarifária na config para calcular_custo usá-la

    bandeira_tipo = cfg_txt.get("bandeira_tipo", "verde")

    config["bandeira_tipo"] = bandeira_tipo

    config["tarifa_bandeira"] = None  # será resolvido dentro de calcular_custo pela tabela

    # Data de início e duração real do ciclo atual (considerando fev 28/29 dias, 30 ou 31)

    hoje = datetime.now()

    dia_fechamento = int(float(config.get("dia_fechamento", 5)))

    data_inicio_ciclo = obter_data_inicio_ciclo(config, cfg_txt, hoje)

    dt_fechamento_prevista, dias_ciclo_previsto = obter_janela_ciclo_atual(data_inicio_ciclo, dia_fechamento)

    mes_referencia_ciclo = calcular_mes_referencia_ciclo_aberto(data_inicio_ciclo, dia_fechamento, hoje)

    

    dias_decorridos = max(1, (hoje.date() - data_inicio_ciclo.date()).days + 1)

    dias_decorridos_exatos = max(1.0, (hoje - data_inicio_ciclo).total_seconds() / 86400.0)

    dias_projecao = max(dias_decorridos_exatos, float(dias_ciclo_previsto))

    media_diaria = consumo_ciclo / dias_decorridos_exatos

    projecao_mensal_kwh = media_diaria * dias_projecao

    projecao_custo = calcular_custo(projecao_mensal_kwh, config)["total"]

    conn.close()

    # Status e conectividade do ESP32 em tempo real

    agora = datetime.now()

    ultimo_visto = esp_telemetria.get("ultimo_visto")

    if esp_telemetria.get("status") == "offline" or not ultimo_visto:

        is_online = False

        segundos_atras = int((agora - ultimo_visto).total_seconds()) if ultimo_visto else None

    else:

        segundos_atras = int((agora - ultimo_visto).total_seconds())

        # Considera online se o último batimento ou pulso ocorreu há menos de 45 segundos

        is_online = (segundos_atras <= 45)

    if not ultimo_visto:

        ultimo_visto_txt = "Aguardando 1º contato"

    elif segundos_atras < 5:

        ultimo_visto_txt = "Agora mesmo"

    elif segundos_atras < 60:

        ultimo_visto_txt = f"Há {segundos_atras}s"

    elif segundos_atras < 3600:

        ultimo_visto_txt = f"Há {segundos_atras // 60} min"

    else:

        ultimo_visto_txt = ultimo_visto.strftime("%d/%m %H:%M")

    info_esp = {

        "online": is_online,

        "ultimo_visto_txt": ultimo_visto_txt,

        "segundos_atras": segundos_atras,

        "ip": esp_telemetria.get("ip") or "--",

        "rssi": esp_telemetria.get("rssi"),

        "sd_status": esp_telemetria.get("sd_status", "DESCONHECIDO")

    }

    # Cálculo de Potência Instantânea e Custo Horário em Tempo Real
    pot_w = float(esp_telemetria.get("potencia_w") or 0.0)
    # Trava de segurança: rejeita picos espúrios de ruído acima de 15.000W
    if pot_w > 15000.0:
        pot_w = 15000.0

    ultimo_p_t = esp_telemetria.get("ultimo_pulso_tempo")
    if ultimo_p_t:
        seg_sem_pulso = max(0.5, (agora - ultimo_p_t).total_seconds())
        # Decaimento dinâmico imediato:
        # 1 pulso = 4.500 Joules (Ws). Se passaram 't' segundos sem novo pulso, a potência real atual máxima é 4.500 / t.
        # Isso faz os Watts baixarem suave e imediatamente quando um aparelho é desligado!
        teto_fisico = 4500.0 / seg_sem_pulso
        if teto_fisico < pot_w:
            pot_w = round(teto_fisico, 1)
    elif not is_online:
        pot_w = 0.0

    tarifa_efetiva = (custos.get("total", 0.0) / max(0.01, custos.get("consumo_kwh", 1.0))) if custos.get("consumo_kwh", 0) > 0 else (custos.get("tarifa", 0.7894) / 0.75)
    custo_hora = round((pot_w / 1000.0) * tarifa_efetiva, 2)

    if pot_w < 400:
        faixa_pot = "economico"
        faixa_pot_txt = "Standby"
        faixa_pot_cor = "emerald"
    elif pot_w < 1500:
        faixa_pot = "moderado"
        faixa_pot_txt = "Moderado"
        faixa_pot_cor = "cyan"
    elif pot_w < 3500:
        faixa_pot = "alerta"
        faixa_pot_txt = "Demanda Alta"
        faixa_pot_cor = "amber"
    else:
        faixa_pot = "critico"
        faixa_pot_txt = "Pico Extremo"
        faixa_pot_cor = "rose"

    info_esp["potencia_w"] = pot_w

    return {
        "potencia_ao_vivo": {
            "watts": pot_w,
            "kw": round(pot_w / 1000.0, 2),
            "custo_hora": custo_hora,
            "faixa": faixa_pot,
            "faixa_txt": faixa_pot_txt,
            "faixa_cor": faixa_pot_cor
        },
        "kwh_atual": round(kwh_atual, 3),

        "leitura_inicial": round(leitura_inicial, 2),

        "consumo_ciclo": round(consumo_ciclo, 3),

        "consumo_mes": round(consumo_ciclo, 3),

        "custo_mes": round(custos["total"], 2),

        "detalhes_custo": custos,

        "data_hora": data_hora,

        "data_inicio_ciclo": data_inicio_ciclo.strftime("%d/%m/%Y"),

        "data_inicio_ciclo_iso": data_inicio_ciclo.strftime("%Y-%m-%d"),

        "mes_referencia_ciclo": mes_referencia_ciclo,

        "dias_ciclo_previsto": dias_ciclo_previsto,

        "data_fechamento_prevista": dt_fechamento_prevista.strftime("%d/%m/%Y"),

        "data_fechamento_prevista_iso": dt_fechamento_prevista.strftime("%Y-%m-%d"),

        "fechamento_pendente": bool(hoje.date() >= dt_fechamento_prevista.date()),

        "dias_decorridos": dias_decorridos,

        "pico_demanda": round(pico_demanda, 2),

        "media_diaria": round(media_diaria, 3),

        "projecao_kwh": round(projecao_mensal_kwh, 2),

        "projecao_custo": round(projecao_custo, 2),

        "config": config,

        "bandeiras_tabela": BANDEIRAS_TABELA,
        "bandeira_atual": bandeira_tipo,
        "bandeiras": {
            "atual": bandeira_tipo,
            "tarifas": {
                "verde": float(config.get("tarifa_bandeira_verde", 0.0)),
                "amarela": float(config.get("tarifa_bandeira_amarela", 0.01885)),
                "vermelha1": float(config.get("tarifa_bandeira_vermelha1", 0.04463)),
                "vermelha2": float(config.get("tarifa_bandeira_vermelha2", 0.07877)),
                "escassez": float(config.get("tarifa_bandeira_escassez", 0.14200))
            }
        },
        "icms_config": {
            "faixa1_limite": float(config.get("icms_faixa1_limite", 90.0)),
            "faixa1_aliquota": float(config.get("icms_faixa1_aliquota", 0.0)),
            "faixa2_limite": float(config.get("icms_faixa2_limite", 200.0)),
            "faixa2_aliquota": float(config.get("icms_faixa2_aliquota", 12.0)),
            "faixa3_aliquota": float(config.get("icms_faixa3_aliquota", config.get("icms", 18.0)))
        },

        "esp": info_esp,

        "esp_config": {

            "ssid": cfg_txt.get("wifi_ssid", ""),

            "mqtt_server": cfg_txt.get("mqtt_server", "")

        }

    }


# --- ROTAS DE BANDEIRA TARIFÁRIA (SELEÇÃO E EDIÇÃO DINÂMICA) ---

@router.post("/api/bandeira/selecionar")
def api_selecionar_bandeira(tipo: str = Form(...)):
    tipo_limpo = tipo.strip().lower()
    if tipo_limpo not in BANDEIRAS_TABELA:
        tipo_limpo = "verde"
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("INSERT OR REPLACE INTO configuracoes_texto (chave, valor) VALUES ('bandeira_tipo', ?)", (tipo_limpo,))
    conn.commit()
    conn.close()
    info_b = BANDEIRAS_TABELA.get(tipo_limpo, {})
    registrar_auditoria("BANDEIRA", "Mudança de Bandeira Tarifária", f"Bandeira alterada para {info_b.get('nome', tipo_limpo)} (Tarifa: R$ {info_b.get('tarifa', 0.0):.5f}/kWh)", "INFO", "Painel Web")
    return {"status": "sucesso", "bandeira_tipo": tipo_limpo}


@router.post("/api/bandeira/editar")
def api_editar_tarifa_bandeira(tipo: str = Form(...), valor: float = Form(...)):
    tipo_limpo = tipo.strip().lower()
    if tipo_limpo not in BANDEIRAS_TABELA:
        return {"status": "erro", "mensagem": "Bandeira inválida"}
    chave = f"tarifa_bandeira_{tipo_limpo}"
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES (?, ?)", (chave, float(valor)))
    conn.commit()
    conn.close()
    registrar_auditoria("BANDEIRA", "Edição de Tarifa da Bandeira", f"Tarifa da bandeira {tipo_limpo.upper()} alterada para R$ {float(valor):.5f}/kWh", "AVISO", "Painel Web")
    return {"status": "sucesso", "tipo": tipo_limpo, "novo_valor": float(valor)}


# --- ROTA DE CONFIGURAÇÃO DE FAIXAS DE ICMS PROGRESSIVO ---

@router.post("/api/icms/editar")
def api_editar_icms(
    faixa1_limite: float = Form(90.0),
    faixa1_aliquota: float = Form(0.0),
    faixa2_limite: float = Form(200.0),
    faixa2_aliquota: float = Form(12.0),
    faixa3_aliquota: float = Form(18.0)
):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('icms_faixa1_limite', ?)", (float(faixa1_limite),))
    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('icms_faixa1_aliquota', ?)", (float(faixa1_aliquota),))
    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('icms_faixa2_limite', ?)", (float(faixa2_limite),))
    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('icms_faixa2_aliquota', ?)", (float(faixa2_aliquota),))
    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('icms_faixa3_aliquota', ?)", (float(faixa3_aliquota),))
    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('icms', ?)", (float(faixa3_aliquota),))
    conn.commit()
    conn.close()
    registrar_auditoria("ICMS", "Atualização das Faixas de ICMS SP", f"Faixa 1 (até {faixa1_limite:g} kWh): {faixa1_aliquota}% | Faixa 2 (até {faixa2_limite:g} kWh): {faixa2_aliquota}% | Faixa 3 (> {faixa2_limite:g} kWh): {faixa3_aliquota}%", "INFO", "Painel Web")
    return {
        "status": "sucesso",
        "faixa1_limite": float(faixa1_limite),
        "faixa1_aliquota": float(faixa1_aliquota),
        "faixa2_limite": float(faixa2_limite),
        "faixa2_aliquota": float(faixa2_aliquota),
        "faixa3_aliquota": float(faixa3_aliquota)
    }


@router.post("/api/config/tarifas")
def save_config_tarifas(
    bandeira_tipo: Optional[str] = Form("verde"),
    tarifa: float = Form(...),
    icms: Optional[float] = Form(18.0),
    pis: float = Form(...),
    cofins: float = Form(...),
    cosip: float = Form(...),
):
    """Salva exclusivamente tarifas e tributos do ciclo atual, sem tocar na leitura inicial nem nos pulsos."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('tarifa', ?)", (float(tarifa),))
        cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('icms', ?)", (float(icms if icms is not None else 18.0),))
        cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('pis', ?)", (float(pis),))
        cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('cofins', ?)", (float(cofins),))
        cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('cosip', ?)", (float(cosip),))

        bandeira_tipo_limpa = (bandeira_tipo or "verde").strip().lower()
        if bandeira_tipo_limpa not in BANDEIRAS_TABELA:
            bandeira_tipo_limpa = "verde"
        cursor.execute("INSERT OR REPLACE INTO configuracoes_texto (chave, valor) VALUES ('bandeira_tipo', ?)", (bandeira_tipo_limpa,))
        conn.commit()
    finally:
        conn.close()

    registrar_auditoria(
        "TARIFA",
        "Alteração Independente de Tarifas e Tributos",
        f"Bandeira: {bandeira_tipo_limpa} | Tarifa Base: R$ {tarifa:.4f} | PIS: {pis:.2f}% | COFINS: {cofins:.2f}% | COSIP: R$ {cosip:.2f} (Leitura do ciclo preservada)",
        "INFO",
        "Painel Web",
    )
    return {"status": "sucesso", "mensagem": "Tarifas e tributos atualizados com sucesso (leitura atual preservada)!"}


@router.post("/api/config/ciclo")
def save_config_ciclo(
    dia_fechamento: float = Form(5.0),
    data_inicio_ciclo: Optional[str] = Form(None),
    leitura_inicial: Optional[float] = Form(None),
    recalibrar_consumo: Optional[str] = Form("0"),
):
    """Salva datas do ciclo atual e, opcionalmente, a leitura inicial sem zerar pulsos acidentalmente."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('dia_fechamento', ?)", (float(dia_fechamento),))
        if data_inicio_ciclo and data_inicio_ciclo.strip():
            cursor.execute("INSERT OR REPLACE INTO configuracoes_texto (chave, valor) VALUES ('data_inicio_ciclo', ?)", (data_inicio_ciclo.strip(),))

        cursor.execute("SELECT valor FROM configuracoes WHERE chave='leitura_inicial'")
        row_ant = cursor.fetchone()
        leitura_antiga = float(row_ant[0]) if row_ant else 0.0
        recalibrar = str(recalibrar_consumo or "0").strip() == "1"

        if leitura_inicial is not None and (abs(round(leitura_antiga, 2) - round(float(leitura_inicial), 2)) > 0.009):
            cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('leitura_inicial', ?)", (float(leitura_inicial),))

        if recalibrar:
            cursor.execute("SELECT valor FROM configuracoes WHERE chave='ultimo_pulsos_esp'")
            row_last_p = cursor.fetchone()
            ultimo_p = float(row_last_p[0]) if row_last_p else 0.0
            cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('pulsos_iniciais_ciclo', ?)", (ultimo_p,))
            l_ref = float(leitura_inicial) if leitura_inicial is not None else leitura_antiga
            cursor.execute("INSERT INTO historico_consumo (timestamp, kwh) VALUES (datetime('now', 'localtime'), ?)", (l_ref,))

        conn.commit()
    finally:
        conn.close()

    registrar_auditoria(
        "CICLO",
        "Atualização de Parâmetros do Ciclo",
        f"Início: {data_inicio_ciclo or '-'} | Dia Fechamento: {dia_fechamento:g} | Recalibrar pulsos: {'Sim' if recalibrar else 'Não'}",
        "AVISO" if recalibrar else "INFO",
        "Painel Web",
    )
    return {
        "status": "sucesso",
        "mensagem": "Parâmetros do ciclo atualizados com sucesso!" + (" (Contagem reiniciada na leitura informada.)" if recalibrar else " (Consumo acumulado preservado.)"),
    }


@router.post("/api/config")

def save_config(

    leitura_inicial: float = Form(...),

    dia_fechamento: float = Form(5.0),

    data_inicio_ciclo: Optional[str] = Form(None),

    bandeira_tipo: Optional[str] = Form("verde"),

    tarifa: float = Form(...),

    icms: Optional[float] = Form(18.0),

    pis: float = Form(...),

    cofins: float = Form(...),

    cosip: float = Form(...),

    recalibrar_consumo: Optional[str] = Form("0"),

):

    conn = get_db_connection()

    cursor = conn.cursor()

    # Verifica se a Leitura Inicial Física foi alterada (ignorando diferença de arredondamento de 2 casas)

    cursor.execute("SELECT valor FROM configuracoes WHERE chave='leitura_inicial'")

    row_ant = cursor.fetchone()

    leitura_antiga = row_ant[0] if row_ant else None

    if leitura_antiga is None or abs(round(float(leitura_antiga), 2) - round(float(leitura_inicial), 2)) > 0.009:

        cursor.execute("UPDATE configuracoes SET valor=? WHERE chave='leitura_inicial'", (leitura_inicial,))

    if str(recalibrar_consumo or "0").strip() == "1":

        cursor.execute("SELECT valor FROM configuracoes WHERE chave='ultimo_pulsos_esp'")

        row_last_p = cursor.fetchone()

        ultimo_p = row_last_p[0] if row_last_p else 0.0

        cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('pulsos_iniciais_ciclo', ?)", (ultimo_p,))

        cursor.execute("INSERT INTO historico_consumo (timestamp, kwh) VALUES (datetime('now', 'localtime'), ?)", (leitura_inicial,))

    # Atualiza as demais configurações sem zerar o ciclo

    cursor.execute("UPDATE configuracoes SET valor=? WHERE chave='dia_fechamento'", (dia_fechamento,))

    cursor.execute("UPDATE configuracoes SET valor=? WHERE chave='tarifa'", (tarifa,))

    cursor.execute("UPDATE configuracoes SET valor=? WHERE chave='icms'", (icms,))

    cursor.execute("UPDATE configuracoes SET valor=? WHERE chave='pis'", (pis,))

    cursor.execute("UPDATE configuracoes SET valor=? WHERE chave='cofins'", (cofins,))

    cursor.execute("UPDATE configuracoes SET valor=? WHERE chave='cosip'", (cosip,))

    # Salva a data de início exata do ciclo se fornecida

    if data_inicio_ciclo and data_inicio_ciclo.strip():

        cursor.execute("INSERT OR REPLACE INTO configuracoes_texto (chave, valor) VALUES ('data_inicio_ciclo', ?)", (data_inicio_ciclo.strip(),))

    # Salva a bandeira tarifária selecionada

    bandeira_tipo_limpa = (bandeira_tipo or "verde").strip().lower()

    if bandeira_tipo_limpa not in BANDEIRAS_TABELA:

        bandeira_tipo_limpa = "verde"

    cursor.execute("INSERT OR REPLACE INTO configuracoes_texto (chave, valor) VALUES ('bandeira_tipo', ?)", (bandeira_tipo_limpa,))

    conn.commit()

    conn.close()

    registrar_auditoria("CONFIG", "Alteração de Parâmetros e Tributos", f"Tarifa Base: R$ {tarifa:.4f} | ICMS: {icms}% | PIS: {pis}% | COFINS: {cofins}% | COSIP: R$ {cosip:.2f} | Leitura Inicial: {leitura_inicial:.2f} kWh | Dia Fechamento: {dia_fechamento:g}", "INFO", "Painel Web")
    return {"status": "ok"}


@router.post("/api/esp32/config")

def save_esp32_config(

    ssid: str = Form(...),

    password: str = Form(""),

    mqtt_server: str = Form(...)

):

    """Envia novas configurações de Wi-Fi e Broker MQTT para o ESP32 salvar na memória permanente."""

    ssid = ssid.strip()

    password = password.strip()

    mqtt_server = mqtt_server.strip()

    if not ssid:

        return {"status": "erro", "mensagem": "O nome da rede Wi-Fi (SSID) não pode ser vazio."}

    if not mqtt_server:

        return {"status": "erro", "mensagem": "O IP do servidor MQTT não pode ser vazio."}

    # Salva no banco de dados local para persistência e preenchimento da tela

    conn = get_db_connection()

    cursor = conn.cursor()

    cursor.execute("INSERT OR REPLACE INTO configuracoes_texto (chave, valor) VALUES ('wifi_ssid', ?)", (ssid,))

    cursor.execute("INSERT OR REPLACE INTO configuracoes_texto (chave, valor) VALUES ('mqtt_server', ?)", (mqtt_server,))

    conn.commit()

    conn.close()

    # Prepara payload JSON para o ESP32

    payload = json.dumps({

        "ssid": ssid,

        "password": password,

        "mqtt_server": mqtt_server

    })

    try:

        # Publica no tópico que o ESP32 escuta

        mqtt_client.publish("home/energia/config/set", payload, qos=1)

        return {

            "status": "sucesso",

            "mensagem": f"Configurações enviadas ao ESP32 via MQTT! O microcontrolador salvará na memória permanente e reiniciará conectado à rede '{ssid}'."

        }

    except Exception as e:

        return {"status": "erro", "mensagem": f"Erro ao enviar comando via MQTT: {e}"}


@router.post("/api/sincronizar-zerar-ciclo")

def sincronizar_zerar_ciclo():

    """Zera o consumo do ciclo atual a partir do instante atual, mantendo a leitura inicial."""

    conn = get_db_connection()

    cursor = conn.cursor()

    cursor.execute("SELECT valor FROM configuracoes WHERE chave='ultimo_pulsos_esp'")

    row_p = cursor.fetchone()

    ultimo_p = row_p[0] if row_p else 0.0

    cursor.execute("SELECT valor FROM configuracoes WHERE chave='leitura_inicial'")

    row_l = cursor.fetchone()

    leitura_ini = row_l[0] if row_l else 2504.0

    # Define o offset de pulsos para o valor atual do ESP32

    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('pulsos_iniciais_ciclo', ?)", (ultimo_p,))

    cursor.execute("INSERT INTO historico_consumo (timestamp, kwh) VALUES (datetime('now', 'localtime'), ?)", (leitura_ini,))

    conn.commit()

    conn.close()

    registrar_auditoria("CICLO", "Sincronização / Ponto Zero do Ciclo", f"Offset recalibrado para {int(ultimo_p)} pulsos do ESP32 (Leitura: {leitura_ini:.2f} kWh)", "AVISO", "Painel Web")
    return {"status": "sucesso", "mensagem": f"Ponto de partida sincronizado com {int(ultimo_p)} pulsos do ESP32."}


@router.get("/api/historico")

def get_historico(

    tipo: str = Query("diario"),

    data_inicio: Optional[str] = Query(None),

    data_fim: Optional[str] = Query(None)

):

    conn = get_db_connection()

    cursor = conn.cursor()

    cursor.execute("SELECT chave, valor FROM configuracoes")

    config = dict(cursor.fetchall())

    cursor.execute("SELECT chave, valor FROM configuracoes_texto")

    cfg_txt = dict(cursor.fetchall()) if cursor else {}

    bandeira_tipo = cfg_txt.get("bandeira_tipo", "verde").strip().lower()

    if bandeira_tipo not in BANDEIRAS_TABELA:

        bandeira_tipo = "verde"

    config["bandeira_tipo"] = bandeira_tipo

    tarifa = config.get("tarifa", 0.63)

    fator_impostos = 1.0 - ((config.get("icms", 18.0) + config.get("pis", 0.9) + config.get("cofins", 4.2)) / 100.0)

    labels = []

    valores_kwh = []

    valores_rs = []

    if tipo == "custom" and data_inicio and data_fim:

        cursor.execute("""

            SELECT date(timestamp) as dia, (MAX(kwh) - MIN(kwh)) as consumo

            FROM historico_consumo

            WHERE timestamp >= ? AND timestamp <= ?

            GROUP BY date(timestamp)

            ORDER BY dia ASC

        """, (f"{data_inicio} 00:00:00", f"{data_fim} 23:59:59"))

        rows = cursor.fetchall()

        for r in rows:

            labels.append(datetime.strptime(r[0], "%Y-%m-%d").strftime("%d/%m"))

            c = round(r[1] or 0.0, 3)

            valores_kwh.append(c)

            custo = (c * tarifa / fator_impostos) if fator_impostos > 0 else (c * tarifa)

            valores_rs.append(round(custo, 2))

    elif tipo == "ciclo":

        dt_ini_ciclo = obter_data_inicio_ciclo(config, cfg_txt)

        cursor.execute("""

            SELECT date(timestamp) as dia, (MAX(kwh) - MIN(kwh)) as consumo

            FROM historico_consumo

            WHERE timestamp >= ?

            GROUP BY date(timestamp)

            ORDER BY dia ASC

        """, (f"{dt_ini_ciclo.strftime('%Y-%m-%d')} 00:00:00",))

        rows = cursor.fetchall()

        for r in rows:

            labels.append(datetime.strptime(r[0], "%Y-%m-%d").strftime("%d/%m"))

            c = round(r[1] or 0.0, 3)

            valores_kwh.append(c)

            custo = (c * tarifa / fator_impostos) if fator_impostos > 0 else (c * tarifa)

            valores_rs.append(round(custo, 2))

    elif tipo == "diario":

        cursor.execute("""

            SELECT strftime('%H:00', timestamp) as hora, (MAX(kwh) - MIN(kwh)) as consumo

            FROM historico_consumo

            WHERE timestamp >= date('now', 'localtime', 'start of day')

            GROUP BY strftime('%H', timestamp)

            ORDER BY hora ASC

        """)

        rows = cursor.fetchall()

        mapa_horas = {r[0]: round(r[1] or 0.0, 3) for r in rows}

        for h in range(24):

            hora_str = f"{h:02d}:00"

            labels.append(hora_str)

            c = mapa_horas.get(hora_str, 0.0)

            valores_kwh.append(c)

            custo = (c * tarifa / fator_impostos) if fator_impostos > 0 else (c * tarifa)

            valores_rs.append(round(custo, 2))

    elif tipo == "semanal":

        cursor.execute("""

            SELECT date(timestamp) as dia, strftime('%w', timestamp) as dia_semana, (MAX(kwh) - MIN(kwh)) as consumo

            FROM historico_consumo

            WHERE timestamp >= date('now', 'localtime', '-6 days')

            GROUP BY date(timestamp)

            ORDER BY date(timestamp) ASC

        """)

        rows = cursor.fetchall()

        dias_semana_map = ['Dom', 'Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb']

        for r in rows:

            dia_str = datetime.strptime(r[0], "%Y-%m-%d").strftime("%d/%m")

            dia_nome = dias_semana_map[int(r[1])]

            labels.append(f"{dia_nome} ({dia_str})")

            c = round(r[2] or 0.0, 3)

            valores_kwh.append(c)

            custo = (c * tarifa / fator_impostos) if fator_impostos > 0 else (c * tarifa)

            valores_rs.append(round(custo, 2))

    elif tipo == "mensal":

        cursor.execute("""

            SELECT date(timestamp) as dia, (MAX(kwh) - MIN(kwh)) as consumo

            FROM historico_consumo

            WHERE timestamp >= date('now', 'localtime', '-29 days')

            GROUP BY date(timestamp)

            ORDER BY date(timestamp) ASC

        """)

        rows = cursor.fetchall()

        for r in rows:

            labels.append(datetime.strptime(r[0], "%Y-%m-%d").strftime("%d/%m"))

            c = round(r[1] or 0.0, 3)

            valores_kwh.append(c)

            custo = (c * tarifa / fator_impostos) if fator_impostos > 0 else (c * tarifa)

            valores_rs.append(round(custo, 2))

    elif tipo == "anual":

        comp_ciclos = construir_comparativo_ciclos(cursor, config, cfg_txt, limite_ciclos=12)

        labels = comp_ciclos["labels"]

        valores_kwh = comp_ciclos["kwh"]

        valores_rs = comp_ciclos["custos"]

    conn.close()

    return {

        "tipo": tipo,

        "labels": labels,

        "kwh": valores_kwh,

        "rs": valores_rs

    }


# --- GERENCIAMENTO PERMANENTE DE FATURAS FECHADAS ---

@router.get("/api/faturas")

def get_faturas():

    conn = get_db_connection()

    cursor = conn.cursor()

    cursor.execute("""

        SELECT id, mes_referencia, data_inicio, data_fim, leitura_inicial, leitura_final, consumo_kwh, valor_total, detalhes_json

        FROM faturas_historico

        ORDER BY id DESC

    """)

    rows = cursor.fetchall()

    conn.close()

    faturas = []

    for idx, r in enumerate(rows):

        det = json.loads(r[8]) if r[8] else {}
        dt_ini_p = parse_data_br(r[2])
        dt_fim_p = parse_data_br(r[3])
        bloqueio = calcular_bloqueio_edicao_fatura(det, r[3])

        faturas.append({

            "id": r[0],

            "mes_referencia": r[1],

            "data_inicio": r[2],

            "data_fim": r[3],

            "data_inicio_iso": det.get("data_inicio_ciclo_iso") or (dt_ini_p.strftime("%Y-%m-%d") if dt_ini_p else ""),

            "data_fim_iso": det.get("data_fim_iso") or (dt_fim_p.strftime("%Y-%m-%d") if dt_fim_p else ""),

            "leitura_inicial": float(r[4] or 0.0),

            "leitura_final": float(r[5] or 0.0),

            "consumo_kwh": float(r[6] or 0.0),

            "valor_total": float(r[7] or 0.0),

            "status_fatura": det.get("status_fatura", "fechada"),

            "observacao": det.get("observacao", ""),

            "edicao_bloqueada": bloqueio["edicao_bloqueada"],

            "confirmada_em": bloqueio["confirmada_em"],

            "bloqueia_em": bloqueio["bloqueia_em"],

            "dias_restantes_edicao": bloqueio["dias_restantes_edicao"],

            "motivo_bloqueio": bloqueio["motivo_bloqueio"],

            "is_mais_recente": (idx == 0),

            "detalhes": det

        })

    return faturas


@router.get("/api/faturas/leituras-periodo")
def obter_leituras_periodo(data_inicio: str = Query(...), data_fim: str = Query(...)):
    """Consulta leituras mínima e máxima no histórico para auxiliar correção de ciclo/datas."""
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT MIN(kwh), MAX(kwh), COUNT(*)
            FROM historico_consumo
            WHERE timestamp >= ? AND timestamp <= ?
            """,
            (f"{data_inicio.strip()[:10]} 00:00:00", f"{data_fim.strip()[:10]} 23:59:59"),
        )
        row = cursor.fetchone()
    finally:
        conn.close()

    if row and row[2] and row[2] > 0 and row[0] is not None and row[1] is not None:
        l_ini = round(float(row[0]), 2)
        l_fim = round(float(row[1]), 2)
        return {
            "encontrado": True,
            "registros": int(row[2]),
            "leitura_inicial": l_ini,
            "leitura_final": l_fim,
            "consumo_kwh": round(max(0.0, l_fim - l_ini), 2),
        }
    return {"encontrado": False, "registros": 0}


@router.post("/api/faturas/fechar")

def fechar_fatura(
    mes_referencia: Optional[str] = Form(None),
    data_inicio: Optional[str] = Form(None),
    data_fim: Optional[str] = Form(None),
    leitura_final: Optional[float] = Form(None),
):

    conn = get_db_connection()

    try:

        cursor = conn.cursor()

        cursor.execute("SELECT chave, valor FROM configuracoes")

        config = dict(cursor.fetchall())

        cursor.execute("SELECT chave, valor FROM configuracoes_texto")

        cfg_txt = dict(cursor.fetchall()) if cursor else {}

        # Adiciona bandeira à config para o cálculo correto

        config["bandeira_tipo"] = cfg_txt.get("bandeira_tipo", "verde")

        config["tarifa_bandeira"] = None

        cursor.execute("SELECT kwh, timestamp FROM historico_consumo ORDER BY id DESC LIMIT 1")

        row_last = cursor.fetchone()

        leitura_inicial = float(config.get("leitura_inicial", 2504.0))

        kwh_atual_medidor = float(row_last[0]) if row_last else leitura_inicial
        kwh_fechamento = (
            float(leitura_final)
            if isinstance(leitura_final, (int, float))
            else kwh_atual_medidor
        )

        consumo = round(max(0.0, kwh_fechamento - leitura_inicial), 2)

        custos = calcular_custo(consumo, config)

        agora = datetime.now()

        if isinstance(data_inicio, str) and data_inicio.strip():
            data_ini_dt = parse_data_br(data_inicio.strip()) or obter_data_inicio_ciclo(config, cfg_txt, agora)
        else:
            data_ini_dt = obter_data_inicio_ciclo(config, cfg_txt, agora)

        if isinstance(data_fim, str) and data_fim.strip():
            dt_fim_dt = parse_data_br(data_fim.strip()) or agora
            data_fim_str = dt_fim_dt.strftime("%d/%m/%Y %H:%M") if (":" in data_fim) else f"{dt_fim_dt.strftime('%d/%m/%Y')} {agora.strftime('%H:%M')}"
        else:
            dt_fim_dt = agora
            data_fim_str = agora.strftime("%d/%m/%Y %H:%M")

        data_inicio_str = data_ini_dt.strftime("%d/%m/%Y")

        # Captura pulsos atuais e anteriores para permitir reabertura exata sem perda de pulsos
        cursor.execute("SELECT valor FROM configuracoes WHERE chave='pulsos_iniciais_ciclo'")
        row_p_ini = cursor.fetchone()
        pulsos_iniciais_ant = float(row_p_ini[0]) if row_p_ini else -1.0

        cursor.execute("SELECT valor FROM configuracoes WHERE chave='ultimo_pulsos_esp'")
        row_p = cursor.fetchone()
        ultimo_p = float(row_p[0]) if row_p else 0.0

        custos["pulsos_iniciais_ciclo_anterior"] = pulsos_iniciais_ant
        custos["data_inicio_ciclo_iso"] = data_ini_dt.strftime("%Y-%m-%d")
        custos["data_fim_iso"] = dt_fim_dt.strftime("%Y-%m-%d")
        custos["status_fatura"] = "fechada"
        custos["confirmada_em"] = agora.strftime("%Y-%m-%d %H:%M:%S")
        custos["observacao"] = ""
        custos["tarifas_snapshot"] = {
            "tarifa": float(config.get("tarifa", 0.79)),
            "pis": float(config.get("pis", 0.9)),
            "cofins": float(config.get("cofins", 4.2)),
            "cosip": float(config.get("cosip", 12.50)),
            "bandeira_tipo": config.get("bandeira_tipo", "verde"),
            "icms_faixa1_limite": float(config.get("icms_faixa1_limite", 90.0)),
            "icms_faixa1_aliquota": float(config.get("icms_faixa1_aliquota", 0.0)),
            "icms_faixa2_limite": float(config.get("icms_faixa2_limite", 200.0)),
            "icms_faixa2_aliquota": float(config.get("icms_faixa2_aliquota", 12.0)),
            "icms_faixa3_aliquota": float(config.get("icms_faixa3_aliquota", config.get("icms", 18.0))),
        }

        if isinstance(mes_referencia, str) and mes_referencia.strip():
            mes_ref_base = mes_referencia.strip()
        else:
            mes_ref_base = calcular_mes_referencia_ciclo(data_ini_dt, dt_fim_dt)

        mes_ref = mes_ref_base
        sufixo = 2
        while True:
            cursor.execute("SELECT 1 FROM faturas_historico WHERE mes_referencia = ?", (mes_ref,))
            if not cursor.fetchone():
                break
            mes_ref = f"{mes_ref_base} ({sufixo})"
            sufixo += 1

        cursor.execute("""
            INSERT INTO faturas_historico 
            (mes_referencia, data_inicio, data_fim, leitura_inicial, leitura_final, consumo_kwh, valor_total, detalhes_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (mes_ref, data_inicio_str, data_fim_str, leitura_inicial, kwh_fechamento, consumo, custos["total"], json.dumps(custos)))

        cursor.execute("UPDATE configuracoes SET valor=? WHERE chave='leitura_inicial'", (kwh_fechamento,))
        cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('pulsos_iniciais_ciclo', ?)", (ultimo_p,))
        cursor.execute("INSERT OR REPLACE INTO configuracoes_texto (chave, valor) VALUES ('data_inicio_ciclo', ?)", (dt_fim_dt.strftime("%Y-%m-%d"),))

        conn.commit()
    finally:
        conn.close()

    registrar_auditoria("CICLO", f"Fechamento de Fatura ({mes_ref})", f"Fatura de {mes_ref} fechada com consumo de {consumo:.2f} kWh e valor total de R$ {custos['total']:.2f}. Nova leitura inicial: {kwh_fechamento:.2f} kWh.", "INFO", "Painel Web")
    return {

        "status": "sucesso",

        "mensagem": f"Fatura de {mes_ref} fechada e arquivada com sucesso!",

        "nova_leitura_inicial": kwh_fechamento

    }


@router.post("/api/faturas/{fatura_id}/editar")
def editar_fatura(
    fatura_id: int,
    mes_referencia: str = Form(...),
    data_inicio: str = Form(...),
    data_fim: str = Form(...),
    leitura_inicial: float = Form(...),
    leitura_final: float = Form(...),
    consumo_kwh: Optional[float] = Form(None),
    bandeira_tipo: str = Form("verde"),
    tarifa: float = Form(...),
    cosip: float = Form(...),
    pis: float = Form(...),
    cofins: float = Form(...),
    icms_faixa1_limite: Optional[float] = Form(None),
    icms_faixa1_aliquota: Optional[float] = Form(None),
    icms_faixa2_limite: Optional[float] = Form(None),
    icms_faixa2_aliquota: Optional[float] = Form(None),
    icms_faixa3_aliquota: Optional[float] = Form(None),
    status_fatura: str = Form("fechada"),
    observacao: str = Form(""),
):
    """
    Corrige qualquer fatura fechada de forma 100% isolada (sem alterar a leitura atual ou o ciclo em aberto)
    ou coloca a fatura em modo 'analise' (contestação de valor).
    """
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT mes_referencia, data_inicio, data_fim, leitura_inicial, leitura_final, consumo_kwh, valor_total, detalhes_json FROM faturas_historico WHERE id = ?",
            (fatura_id,),
        )
        row_old = cursor.fetchone()
        if not row_old:
            return {"status": "erro", "mensagem": "Fatura não encontrada."}

        (
            old_mes_ref,
            old_data_inicio,
            old_data_fim,
            old_leitura_inicial,
            old_leitura_final,
            old_consumo_kwh,
            old_valor_total,
            old_det_json,
        ) = row_old
        old_det = json.loads(old_det_json) if old_det_json else {}
        bloqueio_atual = calcular_bloqueio_edicao_fatura(old_det, old_data_fim)
        if bloqueio_atual["edicao_bloqueada"]:
            return {"status": "erro", "mensagem": bloqueio_atual["motivo_bloqueio"]}

        mes_ref_limpo = mes_referencia.strip()
        cursor.execute(
            "SELECT id FROM faturas_historico WHERE mes_referencia = ? AND id != ?",
            (mes_ref_limpo, fatura_id),
        )
        if cursor.fetchone():
            return {"status": "erro", "mensagem": f"Já existe outra fatura registrada com a referência '{mes_ref_limpo}'."}

        cursor.execute("SELECT chave, valor FROM configuracoes")
        config_base = dict(cursor.fetchall())

        dt_ini_p = parse_data_br(data_inicio.strip())
        dt_fim_p = parse_data_br(data_fim.strip())
        data_inicio_br = dt_ini_p.strftime("%d/%m/%Y") if dt_ini_p else data_inicio.strip()
        if dt_fim_p:
            data_fim_br = dt_fim_p.strftime("%d/%m/%Y %H:%M") if (":" in data_fim) else dt_fim_p.strftime("%d/%m/%Y")
        else:
            data_fim_br = data_fim.strip()

        cons_calc = (
            round(max(0.0, float(consumo_kwh)), 2)
            if isinstance(consumo_kwh, (int, float))
            else round(max(0.0, float(leitura_final) - float(leitura_inicial)), 2)
        )

        snap_ant = old_det.get("tarifas_snapshot", {})
        cfg_fatura = dict(config_base)
        cfg_fatura["tarifa"] = float(tarifa)
        cfg_fatura["cosip"] = float(cosip)
        cfg_fatura["pis"] = float(pis)
        cfg_fatura["cofins"] = float(cofins)
        cfg_fatura["bandeira_tipo"] = bandeira_tipo.strip().lower()
        cfg_fatura["tarifa_bandeira"] = None
        if icms_faixa1_limite is not None:
            cfg_fatura["icms_faixa1_limite"] = float(icms_faixa1_limite)
        elif "icms_faixa1_limite" in snap_ant:
            cfg_fatura["icms_faixa1_limite"] = float(snap_ant["icms_faixa1_limite"])
        if icms_faixa1_aliquota is not None:
            cfg_fatura["icms_faixa1_aliquota"] = float(icms_faixa1_aliquota)
        elif "icms_faixa1_aliquota" in snap_ant:
            cfg_fatura["icms_faixa1_aliquota"] = float(snap_ant["icms_faixa1_aliquota"])
        if icms_faixa2_limite is not None:
            cfg_fatura["icms_faixa2_limite"] = float(icms_faixa2_limite)
        elif "icms_faixa2_limite" in snap_ant:
            cfg_fatura["icms_faixa2_limite"] = float(snap_ant["icms_faixa2_limite"])
        if icms_faixa2_aliquota is not None:
            cfg_fatura["icms_faixa2_aliquota"] = float(icms_faixa2_aliquota)
        elif "icms_faixa2_aliquota" in snap_ant:
            cfg_fatura["icms_faixa2_aliquota"] = float(snap_ant["icms_faixa2_aliquota"])
        if icms_faixa3_aliquota is not None:
            cfg_fatura["icms_faixa3_aliquota"] = float(icms_faixa3_aliquota)
        elif "icms_faixa3_aliquota" in snap_ant:
            cfg_fatura["icms_faixa3_aliquota"] = float(snap_ant["icms_faixa3_aliquota"])

        custos = calcular_custo(cons_calc, cfg_fatura)
        status_limpo = "analise" if str(status_fatura).strip().lower() == "analise" else "fechada"
        old_status = str(old_det.get("status_fatura", "fechada")).strip().lower()
        obs_limpa = str(observacao or "").strip()

        if "pulsos_iniciais_ciclo_anterior" in old_det:
            custos["pulsos_iniciais_ciclo_anterior"] = old_det["pulsos_iniciais_ciclo_anterior"]
        custos["data_inicio_ciclo_iso"] = dt_ini_p.strftime("%Y-%m-%d") if dt_ini_p else old_det.get("data_inicio_ciclo_iso", "")
        custos["data_fim_iso"] = dt_fim_p.strftime("%Y-%m-%d") if dt_fim_p else old_det.get("data_fim_iso", "")
        custos["status_fatura"] = status_limpo
        if status_limpo == "fechada":
            if old_status != "fechada":
                custos["confirmada_em"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            else:
                custos["confirmada_em"] = (
                    old_det.get("confirmada_em")
                    or bloqueio_atual.get("confirmada_em")
                    or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                )
        custos["observacao"] = obs_limpa
        custos["tarifas_snapshot"] = {
            "tarifa": float(cfg_fatura["tarifa"]),
            "pis": float(cfg_fatura["pis"]),
            "cofins": float(cfg_fatura["cofins"]),
            "cosip": float(cfg_fatura["cosip"]),
            "bandeira_tipo": cfg_fatura["bandeira_tipo"],
            "icms_faixa1_limite": float(cfg_fatura.get("icms_faixa1_limite", 90.0)),
            "icms_faixa1_aliquota": float(cfg_fatura.get("icms_faixa1_aliquota", 0.0)),
            "icms_faixa2_limite": float(cfg_fatura.get("icms_faixa2_limite", 200.0)),
            "icms_faixa2_aliquota": float(cfg_fatura.get("icms_faixa2_aliquota", 12.0)),
            "icms_faixa3_aliquota": float(cfg_fatura.get("icms_faixa3_aliquota", 18.0)),
        }

        mudancas = []
        if old_status != status_limpo:
            lbl_old = "Em Análise" if old_status == "analise" else "Fechada (Confirmada)"
            lbl_new = "Em Análise" if status_limpo == "analise" else "Fechada (Confirmada)"
            mudancas.append(f"Situação: {lbl_old} → {lbl_new}")
        if str(old_mes_ref or "").strip() != mes_ref_limpo:
            mudancas.append(f"Referência: {old_mes_ref} → {mes_ref_limpo}")
        if str(old_data_inicio or "").strip() != data_inicio_br or str(old_data_fim or "").strip() != data_fim_br:
            mudancas.append(f"Período: {old_data_inicio}..{old_data_fim} → {data_inicio_br}..{data_fim_br}")
        if abs(float(old_leitura_inicial or 0.0) - float(leitura_inicial)) > 0.009 or abs(float(old_leitura_final or 0.0) - float(leitura_final)) > 0.009:
            mudancas.append(f"Leituras: {float(old_leitura_inicial or 0.0):.2f}–{float(old_leitura_final or 0.0):.2f} → {float(leitura_inicial):.2f}–{float(leitura_final):.2f} kWh")
        if abs(float(old_consumo_kwh or 0.0) - cons_calc) > 0.009:
            mudancas.append(f"Consumo: {float(old_consumo_kwh or 0.0):.2f} → {cons_calc:.2f} kWh")

        old_band = str(snap_ant.get("bandeira_tipo", old_det.get("bandeira_tipo", "verde"))).lower()
        if old_band != cfg_fatura["bandeira_tipo"]:
            mudancas.append(f"Bandeira: {old_band} → {cfg_fatura['bandeira_tipo']}")
        old_tar = float(snap_ant.get("tarifa", old_det.get("tarifa", cfg_fatura["tarifa"])))
        if abs(old_tar - float(tarifa)) > 0.00005:
            mudancas.append(f"Tarifa: R$ {old_tar:.4f} → R$ {float(tarifa):.4f}")
        old_pis = float(snap_ant.get("pis", old_det.get("pis_pct", cfg_fatura["pis"])))
        if abs(old_pis - float(pis)) > 0.009:
            mudancas.append(f"PIS: {old_pis:.2f}% → {float(pis):.2f}%")
        old_cof = float(snap_ant.get("cofins", old_det.get("cofins_pct", cfg_fatura["cofins"])))
        if abs(old_cof - float(cofins)) > 0.009:
            mudancas.append(f"COFINS: {old_cof:.2f}% → {float(cofins):.2f}%")
        old_cos = float(snap_ant.get("cosip", old_det.get("cosip", cfg_fatura["cosip"])))
        if abs(old_cos - float(cosip)) > 0.009:
            mudancas.append(f"COSIP: R$ {old_cos:.2f} → R$ {float(cosip):.2f}")
        if abs(float(old_valor_total or 0.0) - float(custos["total"])) > 0.009:
            mudancas.append(f"Total: R$ {float(old_valor_total or 0.0):.2f} → R$ {float(custos['total']):.2f}")

        hist_alt = list(old_det.get("historico_alteracoes") or [])
        hist_alt.append({
            "data": datetime.now().strftime("%d/%m/%Y %H:%M"),
            "status_anterior": old_status,
            "status_novo": status_limpo,
            "alteracoes": mudancas if mudancas else ["Conferência registrada"],
            "observacao": obs_limpa,
        })
        custos["historico_alteracoes"] = hist_alt

        cursor.execute(
            """
            UPDATE faturas_historico
            SET mes_referencia = ?, data_inicio = ?, data_fim = ?,
                leitura_inicial = ?, leitura_final = ?, consumo_kwh = ?,
                valor_total = ?, detalhes_json = ?
            WHERE id = ?
            """,
            (
                mes_ref_limpo,
                data_inicio_br,
                data_fim_br,
                float(leitura_inicial),
                float(leitura_final),
                cons_calc,
                custos["total"],
                json.dumps(custos),
                fatura_id,
            ),
        )

        conn.commit()
    finally:
        conn.close()

    status_txt = "EM ANÁLISE" if status_limpo == "analise" else "FECHADA"
    registrar_auditoria(
        "CICLO",
        f"Correção de Fatura ({mes_ref_limpo})",
        f"Fatura {old_mes_ref} atualizada para Ref. {mes_ref_limpo} [{status_txt}] | Período: {data_inicio_br} a {data_fim_br} | Consumo: {cons_calc:.2f} kWh | Total: R$ {custos['total']:.2f}"
        + (f" | Obs: {obs_limpa}" if obs_limpa else ""),
        "AVISO" if status_limpo == "analise" else "INFO",
        "Painel Web",
    )
    return {
        "status": "sucesso",
        "mensagem": f"Fatura {mes_ref_limpo} atualizada com sucesso ({status_txt})!",
        "valor_total": custos["total"],
        "consumo_kwh": cons_calc,
    }


# --- ROTA PARA RESETAR MEDIÇÕES ---

@router.post("/api/resetar-dados")

def resetar_dados():

    conn = get_db_connection()

    cursor = conn.cursor()

    cursor.execute("SELECT valor FROM configuracoes WHERE chave='leitura_inicial'")

    row = cursor.fetchone()

    leitura_inicial = row[0] if row else 2504.0

    # Reseta o offset dos pulsos para os pulsos atuais do ESP

    cursor.execute("SELECT valor FROM configuracoes WHERE chave='ultimo_pulsos_esp'")

    row_p = cursor.fetchone()

    ultimo_p = row_p[0] if row_p else 0.0

    cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('pulsos_iniciais_ciclo', ?)", (ultimo_p,))

    cursor.execute("DELETE FROM historico_consumo")

    cursor.execute("INSERT INTO historico_consumo (timestamp, kwh) VALUES (datetime('now', 'localtime'), ?)", (leitura_inicial,))

    conn.commit()

    conn.close()

    return {"status": "sucesso", "mensagem": "Medições em tempo real resetadas (as faturas fechadas foram preservadas)."}


# --- GERADOR DE FATURA PDF ---

@router.get("/gerar-pdf")
@router.get("/gerar-pdf/{fatura_id}")

def gerar_pdf(fatura_id: Optional[int] = None):

    conn = get_db_connection()

    cursor = conn.cursor()

    cursor.execute("SELECT chave, valor FROM configuracoes")

    config = dict(cursor.fetchall())

    # Adiciona configurações de texto e bandeira para cálculo correto

    cursor.execute("SELECT chave, valor FROM configuracoes_texto")

    cfg_txt = dict(cursor.fetchall()) if cursor else {}

    config["bandeira_tipo"] = cfg_txt.get("bandeira_tipo", "verde")

    config["tarifa_bandeira"] = None

    agora_dt = datetime.now()
    emissao_txt = agora_dt.strftime("%d/%m/%Y %H:%M:%S")

    if fatura_id:

        cursor.execute("SELECT mes_referencia, data_inicio, data_fim, leitura_inicial, leitura_final, consumo_kwh, valor_total, detalhes_json FROM faturas_historico WHERE id=?", (fatura_id,))

        row_fat = cursor.fetchone()

        if not row_fat:

            conn.close()

            return HTMLResponse("<h1>Fatura não encontrada</h1>")

        mes_ref, dt_ini, dt_fim, leitura_ini, leitura_fim, consumo, total_val, det_json = row_fat

        custos = json.loads(det_json) if det_json else calcular_custo(consumo, config)

        status_f = custos.get("status_fatura", "fechada")
        obs_f = str(custos.get("observacao") or "").strip()

        if status_f == "analise":
            titulo_fatura = f"FATURA DE ENERGIA - REF. {mes_ref} (EM ANÁLISE / CONTESTADA)"
            mes_ref_badge = f"{mes_ref} (Em Análise)"
            obs_html = f"<p style='font-size:11px;color:#b45309;background:#fef3c7;padding:6px 10px;border-radius:6px;margin:8px 0 0 0;'><b>Em Análise / Contestação:</b> {html_lib.escape(obs_f)}</p>" if obs_f else ""
        else:
            titulo_fatura = f"FATURA DE ENERGIA - REF. {mes_ref}"
            mes_ref_badge = f"{mes_ref} (Fechada)"
            obs_html = f"<p style='font-size:11px;color:#065f46;background:#ecfdf5;border:1px solid #a7f3d0;padding:6px 10px;border-radius:6px;margin:8px 0 0 0;'><b>Nota / Resolução do Fechamento:</b> {html_lib.escape(obs_f)}</p>" if obs_f else ""

        periodo_ciclo_txt = f"{dt_ini} a {dt_fim}"

        hist_alteracoes = custos.get("historico_alteracoes") or []
        if hist_alteracoes:
            linhas_hist = []
            for item in hist_alteracoes:
                dt_h = html_lib.escape(str(item.get("data") or ""))
                s_ant = "Em Análise" if item.get("status_anterior") == "analise" else "Fechada"
                s_nov = "Em Análise" if item.get("status_novo") == "analise" else "Fechada"
                trans_h = f"{s_ant} &rarr; {s_nov}" if s_ant != s_nov else s_nov
                alt_lista = item.get("alteracoes") or []
                alt_txt = html_lib.escape(" | ".join(str(a) for a in alt_lista)) if alt_lista else "-"
                obs_item = str(item.get("observacao") or "").strip()
                obs_item_html = f" &bull; <i>Obs.: {html_lib.escape(obs_item)}</i>" if obs_item else ""
                linhas_hist.append(
                    f"<tr><td style='white-space:nowrap;font-size:11px;color:#475569;'>{dt_h}</td>"
                    f"<td style='white-space:nowrap;font-size:11px;font-weight:700;color:#0f172a;'>{trans_h}</td>"
                    f"<td style='font-size:11px;color:#334155;'>{alt_txt}{obs_item_html}</td></tr>"
                )
            alteracoes_html = (
                "<h3 style='margin-top:24px;font-size:14px;color:#0f172a;'>Histórico de Análise e Correções Realizadas</h3>"
                "<table><thead><tr><th>Data / Hora</th><th>Situação</th><th>Itens Analisados e Alterados</th></tr></thead>"
                f"<tbody>{''.join(linhas_hist)}</tbody></table>"
            )
        else:
            alteracoes_html = ""

    else:

        cursor.execute("SELECT kwh, timestamp FROM historico_consumo ORDER BY id DESC LIMIT 1")

        row_last = cursor.fetchone()

        leitura_ini = config.get("leitura_inicial", 2504.0)

        leitura_fim = row_last[0] if row_last else leitura_ini

        consumo = max(0.0, leitura_fim - leitura_ini)

        custos = calcular_custo(consumo, config)

        dia_fechamento = int(float(config.get("dia_fechamento", 5)))
        dt_ini_ciclo = obter_data_inicio_ciclo(config, cfg_txt, agora_dt)
        dt_fech_prev, dias_ciclo_prev = obter_janela_ciclo_atual(dt_ini_ciclo, dia_fechamento)
        mes_ref_calc = calcular_mes_referencia_ciclo_aberto(dt_ini_ciclo, dia_fechamento, agora_dt)

        titulo_fatura = f"DEMONSTRATIVO DE FATURA ATUAL - REF. {mes_ref_calc} (EM ABERTO)"

        mes_ref_badge = f"{mes_ref_calc} (Em Aberto)"

        periodo_ciclo_txt = f"{dt_ini_ciclo.strftime('%d/%m/%Y')} até {agora_dt.strftime('%d/%m/%Y')} (Prev. fechamento: {dt_fech_prev.strftime('%d/%m/%Y')} • ciclo {dias_ciclo_prev}d)"
        obs_html = ""
        alteracoes_html = ""

    conn.close()

    snap_pdf = custos.get("tarifas_snapshot", {}) if isinstance(custos, dict) else {}
    pis_pdf = float(custos.get("pis_pct") if custos.get("pis_pct") is not None else snap_pdf.get("pis", config.get("pis", 0.9)))
    cofins_pdf = float(custos.get("cofins_pct") if custos.get("cofins_pct") is not None else snap_pdf.get("cofins", config.get("cofins", 4.2)))

    band_nome = custos.get("bandeira_nome", "Bandeira Verde")
    band_tarifa = custos.get("tarifa_bandeira", 0.0)
    band_val_bruto = custos.get("bruto_bandeira", 0.0)

    if band_tarifa > 0:
        linha_bandeira = f"<tr><td><b>Adicional {band_nome}</b></td><td>{consumo:.2f} kWh x R$ {band_tarifa:.5f}</td><td>R$ {band_val_bruto:.2f}</td></tr>"
    else:
        linha_bandeira = f"<tr><td><b>{band_nome}</b></td><td>Sem acréscimo tarifário (R$ 0,00/kWh)</td><td>R$ 0,00</td></tr>"

    html = f"""

    <!DOCTYPE html><html><head><meta charset='utf-8'>

    <title>Fatura Blackburn-Pulse</title>

    <style>

      body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; padding: 40px; color: #1e293b; background: #fff; }}

      .box {{ border: 2px solid #059669; padding: 30px; border-radius: 12px; max-width: 800px; margin: 0 auto; }}

      .header {{ border-bottom: 2px solid #e2e8f0; padding-bottom: 15px; margin-bottom: 20px; }}

      .title {{ color: #059669; font-size: 24px; font-weight: 800; margin: 0; }}

      .subtitle {{ color: #64748b; font-size: 13px; margin: 4px 0 0 0; }}

      .kpi-grid {{ display: table; width: 100%; table-layout: fixed; background: #f8fafc; padding: 15px; border-radius: 8px; margin-bottom: 25px; box-sizing: border-box; }}

      .kpi-item {{ display: table-cell; width: 33.33%; font-size: 12px; color: #64748b; vertical-align: top; padding-right: 10px; }}

      .kpi-val {{ font-size: 18px; font-weight: 700; color: #0f172a; margin-top: 4px; }}

      table {{ width: 100%; border-collapse: collapse; margin-top: 15px; font-size: 14px; }}

      th {{ background: #f1f5f9; text-align: left; padding: 10px; border-bottom: 2px solid #cbd5e1; font-size: 12px; color: #475569; }}

      td {{ padding: 10px; border-bottom: 1px solid #e2e8f0; }}

      .total-row {{ font-size: 18px; font-weight: 800; color: #059669; background: #ecfdf5; }}

    </style>

    </head>

    <body>

      <div class='box'>

        <div class='header'>

          <div class='title'>&#9889; BLACKBURN-PULSE</div>

          <div class='subtitle'>{titulo_fatura}</div>

          <p style='font-size:12px;color:#334155;margin:8px 0 0 0;'><b>Mês de Referência:</b> {mes_ref_badge} | <b>Período do Ciclo:</b> {periodo_ciclo_txt}</p>
          <p style='font-size:11px;color:#64748b;margin:4px 0 0 0;'><b>Emissão:</b> {emissao_txt} | <b>Unidade Consumidora:</b> #48291 | <b>Bandeira:</b> {band_nome}</p>
          {obs_html}

        </div>

        <div class='kpi-grid'>

          <div class='kpi-item'>LEITURA ANTERIOR (INICIAL)<div class='kpi-val'>{leitura_ini:.2f} kWh</div></div>

          <div class='kpi-item'>LEITURA ATUAL (FINAL)<div class='kpi-val'>{leitura_fim:.2f} kWh</div></div>

          <div class='kpi-item'>CONSUMO FATURADO<div class='kpi-val' style='color:#059669;'>{consumo:.2f} kWh</div></div>

        </div>

        <h3>Detalhamento do Faturamento e Tributos</h3>

        <table>

          <thead>

            <tr><th>Item / Descrição</th><th>Base / Alíquota</th><th>Valor (R$)</th></tr>

          </thead>

          <tbody>

            <tr><td>Consumo Ativo (kWh)</td><td>{consumo:.2f} kWh x R$ {custos.get('tarifa', 0.63):.4f}</td><td>R$ {custos.get('bruto_energia', custos.get('bruto', 0.0)):.2f}</td></tr>

            {linha_bandeira}

            <tr><td>Base de Cálculo Tributária (Impostos "Por Dentro")</td><td>1 - ({custos.get('icms_pct', config.get('icms', 18.0)):.1f}% + {pis_pdf:.2f}% + {cofins_pdf:.2f}%)</td><td>R$ {custos.get('base_calc', 0.0):.2f}</td></tr>

            <tr><td>ICMS Estadual</td><td>{custos.get('icms_pct', 18.0):.1f}% ({custos.get('icms_faixa', 'Padrão SP')})</td><td>R$ {custos.get('val_icms', 0.0):.2f}</td></tr>

            <tr><td>PIS / COFINS Federal</td><td>{pis_pdf:.2f}% + {cofins_pdf:.2f}%</td><td>R$ {(custos.get('val_pis', 0.0) + custos.get('val_cofins', 0.0)):.2f}</td></tr>

            <tr><td>COSIP / CIP (Iluminação Pública)</td><td>Tarifa Fixa Municipal</td><td>R$ {custos.get('cosip', 0.0):.2f}</td></tr>

            <tr class='total-row'><td><b>VALOR TOTAL A PAGAR</b></td><td></td><td><b>R$ {custos.get('total', 0.0):.2f}</b></td></tr>

          </tbody>

        </table>

        {alteracoes_html}

        </div>

    </body></html>

    """

    temp_dir = tempfile.gettempdir()

    html_file = os.path.join(temp_dir, f"fatura_{fatura_id or 'atual'}.html")

    pdf_file = os.path.join(temp_dir, f"fatura_{fatura_id or 'atual'}.pdf")

    with open(html_file, "w", encoding="utf-8") as f:

        f.write(html)

    try:

        subprocess.run(["wkhtmltopdf", html_file, pdf_file], check=True)

        return FileResponse(pdf_file, media_type="application/pdf", filename=f"fatura_blackburn_pulse_{fatura_id or 'atual'}.pdf")

    except Exception:

        return HTMLResponse(content=html)


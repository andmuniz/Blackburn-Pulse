"""
app/services/energia_service.py
Serviço de Energia — Cálculos tributários (ICMS, PIS, COFINS, COSIP, Bandeiras)
e processamento/retomada contínua de leituras do medidor DDS238-4.
"""

import calendar
import math
import sqlite3
import time

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional

from app.core.database import DB_PATH, get_db_connection
from app.models import BANDEIRAS_TABELA


MESES_PT_CURTO = {
    1: "Jan", 2: "Fev", 3: "Mar", 4: "Abr", 5: "Mai", 6: "Jun",
    7: "Jul", 8: "Ago", 9: "Set", 10: "Out", 11: "Nov", 12: "Dez",
}


def obter_data_inicio_ciclo(
    config: dict, cfg_txt: Optional[dict] = None, agora: Optional[datetime] = None
) -> datetime:
    """Resolve a data de início do ciclo atual (prioriza data salva; fallback pelo dia de fechamento)."""
    agora = agora or datetime.now()
    cfg_txt = cfg_txt or {}

    data_salva_txt = cfg_txt.get("data_inicio_ciclo")
    if data_salva_txt:
        try:
            return datetime.strptime(str(data_salva_txt).strip()[:10], "%Y-%m-%d")
        except Exception:
            pass

    dia_fechamento = max(1, min(31, int(float(config.get("dia_fechamento", 5)))))
    ultimo_dia_atual = calendar.monthrange(agora.year, agora.month)[1]
    dia_atual_valido = min(dia_fechamento, ultimo_dia_atual)

    if agora.day >= dia_atual_valido:
        return agora.replace(day=dia_atual_valido, hour=0, minute=0, second=0, microsecond=0)

    mes_anterior = agora.replace(day=1) - timedelta(days=1)
    ultimo_dia_ant = calendar.monthrange(mes_anterior.year, mes_anterior.month)[1]
    dia_ant_valido = min(dia_fechamento, ultimo_dia_ant)
    return mes_anterior.replace(day=dia_ant_valido, hour=0, minute=0, second=0, microsecond=0)


def obter_janela_ciclo_atual(dt_inicio: datetime, dia_fechamento: int) -> tuple[datetime, int]:
    """
    Calcula a data prevista de fechamento e a duração real em dias (28, 29 em bissexto, 30 ou 31)
    do ciclo iniciado em dt_inicio.
    """
    dia_fech = max(1, min(31, int(dia_fechamento)))
    ult_dia_ini = calendar.monthrange(dt_inicio.year, dt_inicio.month)[1]
    dia_ini_clamped = min(dia_fech, ult_dia_ini)

    if dia_fech - dt_inicio.day >= 15:
        dt_fech_prev = dt_inicio.replace(day=dia_ini_clamped, hour=0, minute=0, second=0, microsecond=0)
        dias_ciclo = max(1, (dt_fech_prev.date() - dt_inicio.date()).days + 1)
    else:
        ny, nm = (dt_inicio.year + 1, 1) if dt_inicio.month == 12 else (dt_inicio.year, dt_inicio.month + 1)
        ult_dia_prox = calendar.monthrange(ny, nm)[1]
        dia_prox_clamped = min(dia_fech, ult_dia_prox)
        dt_fech_prev = datetime(ny, nm, dia_prox_clamped, 0, 0, 0)
        # Se dia_fechamento < dt_inicio.day (ex: início dia 03 e fecha dia 02), o dia de fechamento é inclusivo no ciclo
        extra_inclusivo = 1 if dia_fech < dt_inicio.day else 0
        dias_ciclo = max(1, (dt_fech_prev.date() - dt_inicio.date()).days + extra_inclusivo)

    return dt_fech_prev, dias_ciclo


def obter_janela_ciclo_anterior(dt_ini_aberto: datetime, dia_fechamento: int) -> tuple[datetime, datetime]:
    """Calcula [início, fim] do ciclo imediatamente anterior, tratando fevereiro (28/29 dias) e fechamentos altos (29-31)."""
    dia_fech = max(1, min(31, int(dia_fechamento)))
    dt_ant_fim = dt_ini_aberto - timedelta(days=1)

    py, pm = (dt_ini_aberto.year - 1, 12) if dt_ini_aberto.month == 1 else (dt_ini_aberto.year, dt_ini_aberto.month - 1)
    dia_prev = min(dia_fech, calendar.monthrange(py, pm)[1])
    dt_ant_ini = datetime(py, pm, dia_prev, 0, 0, 0)

    if (dt_ant_fim.date() - dt_ant_ini.date()).days < 14:
        py2, pm2 = (py - 1, 12) if pm == 1 else (py, pm - 1)
        dia_prev2 = min(dia_fech, calendar.monthrange(py2, pm2)[1])
        dt_ant_ini = datetime(py2, pm2, dia_prev2, 0, 0, 0)

    return dt_ant_ini, dt_ant_fim


def calcular_mes_referencia_ciclo(dt_inicio: datetime, dt_fim: datetime) -> str:
    """
    Determina o mês/ano de referência ('MM/YYYY') de um ciclo de faturamento.
    Conta os dias efetivos do ciclo [dt_inicio, dt_fim) quando cruza meses (excluindo o dia de corte)
    e escolhe o mês predominante (em empate, favorece o mês mais antigo).
    Trata corretamente fevereiro com 28 ou 29 dias (ex: 15/02 a 15/03 -> 02/YYYY; 03/02 a 03/03 -> 02/YYYY).
    """
    d_ini = dt_inicio.date() if isinstance(dt_inicio, datetime) else dt_inicio
    d_fim = dt_fim.date() if isinstance(dt_fim, datetime) else dt_fim

    if d_ini > d_fim:
        return d_fim.strftime("%m/%Y")

    # Quando o ciclo cruza a virada do mês, o dia de fechamento é o marco final exclusivo [d_ini, d_fim - 1]
    d_fim_efetivo = (d_fim - timedelta(days=1)) if (d_fim > d_ini and (d_ini.year, d_ini.month) != (d_fim.year, d_fim.month)) else d_fim

    contagem_meses: dict[tuple[int, int], int] = defaultdict(int)
    cursor_dia = d_ini
    while cursor_dia <= d_fim_efetivo:
        contagem_meses[(cursor_dia.year, cursor_dia.month)] += 1
        cursor_dia += timedelta(days=1)

    melhor_ym = min(contagem_meses.items(), key=lambda item: (-item[1], item[0]))[0]
    return f"{melhor_ym[1]:02d}/{melhor_ym[0]}"


def calcular_mes_referencia_ciclo_aberto(
    dt_inicio: datetime, dia_fechamento: int, agora: Optional[datetime] = None
) -> str:
    """
    Calcula o mês de referência ('MM/YYYY') do ciclo em aberto considerando sua data prevista de fechamento,
    garantindo estabilidade desde o primeiro dia mesmo em ciclos curtos ou em fevereiro (28/29 dias).
    """
    agora = agora or datetime.now()
    dt_fech_prev, _ = obter_janela_ciclo_atual(dt_inicio, dia_fechamento)
    if agora <= dt_fech_prev + timedelta(days=15):
        dt_fim_ref = max(agora, dt_fech_prev)
    else:
        dt_fim_ref = agora
    return calcular_mes_referencia_ciclo(dt_inicio, dt_fim_ref)


def formatar_mes_curto(mes_ref: str) -> str:
    """Converte '11/2026' para 'Nov/26' preservando eventuais sufixos."""
    texto = str(mes_ref or "").strip()
    if "/" not in texto:
        return texto
    parte_base = texto.split(" ", 1)[0]
    sufixo = texto[len(parte_base):]
    try:
        m_str, y_str = parte_base.split("/")
        m_int = int(m_str)
        nome = MESES_PT_CURTO.get(m_int, m_str)
        ano_curto = y_str[-2:] if len(y_str) >= 2 else y_str
        return f"{nome}/{ano_curto}{sufixo}"
    except Exception:
        return texto


def chave_ordenacao_mes_ref(mes_ref: str) -> tuple[int, int, str]:
    """Chave cronológica (ano, mes, texto) para ordenar referências 'MM/YYYY'."""
    texto = str(mes_ref or "").strip()
    parte_base = texto.split(" ", 1)[0]
    try:
        m_str, y_str = parte_base.split("/")
        return (int(y_str), int(m_str), texto)
    except Exception:
        return (9999, 12, texto)


def parse_data_br(data_str: Optional[str]) -> Optional[datetime]:
    """Faz parsing tolerante de datas armazenadas como 'DD/MM/YYYY' ou 'DD/MM/YYYY HH:MM' ou ISO."""
    if not data_str:
        return None
    s = str(data_str).strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


DIAS_BLOQUEIO_EDICAO_FECHADA = 5


def calcular_bloqueio_edicao_fatura(
    detalhes: Optional[dict],
    data_fim: Optional[str],
    agora: Optional[datetime] = None,
) -> dict:
    """
    Calcula se a edição de uma fatura fechada deve ficar bloqueada após 5 dias
    a partir da confirmação como 'fechada'. Faturas 'analise' nunca bloqueiam.
    """
    agora = agora or datetime.now()
    det = detalhes if isinstance(detalhes, dict) else {}
    status_fatura = str(det.get("status_fatura", "fechada")).strip().lower()

    if status_fatura == "analise":
        return {
            "edicao_bloqueada": False,
            "confirmada_em": "",
            "bloqueia_em": "",
            "dias_restantes_edicao": None,
            "motivo_bloqueio": "",
        }

    bruto_conf = det.get("confirmada_em")
    usou_fallback_data = False
    if not bruto_conf:
        bruto_conf = det.get("data_fim_iso") or data_fim
        usou_fallback_data = True

    dt_conf = parse_data_br(bruto_conf)
    if not dt_conf:
        return {
            "edicao_bloqueada": False,
            "confirmada_em": "",
            "bloqueia_em": "",
            "dias_restantes_edicao": None,
            "motivo_bloqueio": "",
        }

    if usou_fallback_data and len(str(bruto_conf).strip()) <= 10:
        dt_conf = dt_conf.replace(hour=23, minute=59, second=59)

    dt_limite = dt_conf + timedelta(days=DIAS_BLOQUEIO_EDICAO_FECHADA)
    bloqueada = agora >= dt_limite
    seg_rest = max(0.0, (dt_limite - agora).total_seconds())
    dias_restantes = 0 if bloqueada else max(1, math.ceil(seg_rest / 86400.0))
    motivo = (
        f"Edição bloqueada após {DIAS_BLOQUEIO_EDICAO_FECHADA} dias da confirmação como Fechada. "
        "Eventuais ajustes posteriores devem ser lançados na próxima fatura."
        if bloqueada
        else ""
    )

    return {
        "edicao_bloqueada": bloqueada,
        "confirmada_em": dt_conf.strftime("%Y-%m-%d %H:%M:%S"),
        "bloqueia_em": dt_limite.strftime("%d/%m/%Y %H:%M"),
        "dias_restantes_edicao": dias_restantes,
        "motivo_bloqueio": motivo,
    }


def _janela_ciclo_por_data(dt: datetime, dia_fechamento: int) -> tuple[datetime, datetime]:
    """Calcula a janela [início, fim] do ciclo calendário-tarifário para um timestamp qualquer."""
    dia_clamped = min(dia_fechamento, calendar.monthrange(dt.year, dt.month)[1])
    if dt.day >= dia_clamped:
        win_start = datetime(dt.year, dt.month, dia_clamped, 0, 0, 0)
        ny, nm = (dt.year + 1, 1) if dt.month == 12 else (dt.year, dt.month + 1)
        next_clamped = min(dia_fechamento, calendar.monthrange(ny, nm)[1])
        win_end = datetime(ny, nm, next_clamped, 0, 0, 0) - timedelta(days=1)
    else:
        py, pm = (dt.year - 1, 12) if dt.month == 1 else (dt.year, dt.month - 1)
        prev_clamped = min(dia_fechamento, calendar.monthrange(py, pm)[1])
        win_start = datetime(py, pm, prev_clamped, 0, 0, 0)
        win_end = datetime(dt.year, dt.month, dia_clamped, 0, 0, 0) - timedelta(days=1)
    return win_start, win_end


def construir_comparativo_ciclos(
    cursor: sqlite3.Cursor, config: dict, cfg_txt: Optional[dict] = None, limite_ciclos: int = 12
) -> dict:
    """
    Constrói a série histórica por ciclo de faturamento (faturas fechadas + histórico anterior por ciclo + ciclo em aberto),
    evitando divisão artificial na virada do mês calendário e exibindo o mês de referência correto.
    """
    agora = datetime.now()
    cfg_txt = cfg_txt or {}
    dia_fechamento = max(1, min(31, int(float(config.get("dia_fechamento", 5)))))
    dt_ini_aberto = obter_data_inicio_ciclo(config, cfg_txt, agora)

    itens_por_chave: dict[str, dict] = {}

    # 1. Faturas efetivamente fechadas no banco (fonte definitiva para ciclos encerrados)
    cursor.execute("""
        SELECT mes_referencia, consumo_kwh, valor_total
        FROM faturas_historico
        ORDER BY id ASC
    """)
    refs_fechadas_base = set()
    for mes_ref, cons_kwh, val_tot in cursor.fetchall():
        ref_str = str(mes_ref or "").strip()
        if not ref_str:
            continue
        refs_fechadas_base.add(ref_str.split(" ", 1)[0])
        itens_por_chave[ref_str] = {
            "mes_ref": ref_str,
            "label": formatar_mes_curto(ref_str),
            "kwh": round(float(cons_kwh or 0.0), 2),
            "custo": round(float(val_tot or 0.0), 2),
            "tipo": "fechada",
        }

    # 2. Dados em aberto do ciclo atual
    cursor.execute("SELECT kwh FROM historico_consumo ORDER BY id DESC LIMIT 1")
    row_last = cursor.fetchone()
    leitura_ini_atual = float(config.get("leitura_inicial", 0.0))
    leitura_fim_atual = float(row_last[0]) if row_last else leitura_ini_atual
    consumo_aberto = round(max(0.0, leitura_fim_atual - leitura_ini_atual), 2)
    custos_aberto = calcular_custo(consumo_aberto, config)
    mes_ref_aberto = calcular_mes_referencia_ciclo_aberto(dt_ini_aberto, dia_fechamento, agora)

    # 3. Histórico bruto estritamente anterior ao início do ciclo atual (para meses antigos não fechados manualmente)
    # Agrega por dia diretamente no SQL (máx ~365 linhas) para manter resposta em milissegundos mesmo em bancos grandes
    dt_corte_iso = dt_ini_aberto.strftime("%Y-%m-%d 00:00:00")
    cursor.execute("""
        SELECT date(timestamp) as dia, MIN(kwh), MAX(kwh)
        FROM historico_consumo
        WHERE timestamp < ? AND timestamp >= date('now', 'localtime', '-12 months')
        GROUP BY date(timestamp)
        ORDER BY dia ASC
    """, (dt_corte_iso,))
    rows_antigas = cursor.fetchall()
    if rows_antigas:
        grupos_ciclo: dict[str, dict] = {}
        teto_antigo = dt_ini_aberto - timedelta(days=1)
        cache_ref_janela: dict[tuple[datetime, datetime], str] = {}
        for dia_str, min_k, max_k in rows_antigas:
            if not dia_str:
                continue
            try:
                dt_pt = datetime.strptime(str(dia_str)[:10], "%Y-%m-%d")
            except Exception:
                continue
            win_start, win_end = _janela_ciclo_por_data(dt_pt, dia_fechamento)
            if win_end > teto_antigo:
                win_end = teto_antigo
            if win_end < win_start:
                win_end = win_start
            chave_cache = (win_start, win_end)
            ref_win = cache_ref_janela.get(chave_cache)
            if ref_win is None:
                ref_win = calcular_mes_referencia_ciclo(win_start, win_end + timedelta(days=1))
                cache_ref_janela[chave_cache] = ref_win
            if ref_win in refs_fechadas_base or ref_win == mes_ref_aberto:
                continue
            min_f = float(min_k if min_k is not None else 0.0)
            max_f = float(max_k if max_k is not None else min_f)
            grp = grupos_ciclo.setdefault(ref_win, {"min_kwh": min_f, "max_kwh": max_f})
            grp["min_kwh"] = min(grp["min_kwh"], min_f)
            grp["max_kwh"] = max(grp["max_kwh"], max_f)

        for ref_win, grp in grupos_ciclo.items():
            cons_win = round(max(0.0, grp["max_kwh"] - grp["min_kwh"]), 2)
            if cons_win <= 0:
                continue
            custo_win = calcular_custo(cons_win, config)["total"]
            itens_por_chave[ref_win] = {
                "mes_ref": ref_win,
                "label": formatar_mes_curto(ref_win),
                "kwh": cons_win,
                "custo": round(float(custo_win), 2),
                "tipo": "estimado",
            }

    # 4. Inclui o ciclo atual em aberto com a referência correta (ex: Nov/26 (Atual))
    chave_aberto = mes_ref_aberto if mes_ref_aberto not in itens_por_chave else f"{mes_ref_aberto} (Atual)"
    itens_por_chave[chave_aberto] = {
        "mes_ref": mes_ref_aberto,
        "label": f"{formatar_mes_curto(mes_ref_aberto)} (Atual)",
        "kwh": consumo_aberto,
        "custo": round(float(custos_aberto.get("total", 0.0)), 2),
        "tipo": "aberto",
    }

    ordenados = sorted(itens_por_chave.values(), key=lambda x: chave_ordenacao_mes_ref(x["mes_ref"]))
    if limite_ciclos and len(ordenados) > limite_ciclos:
        ordenados = ordenados[-limite_ciclos:]

    return {
        "labels": [x["label"] for x in ordenados],
        "kwh": [x["kwh"] for x in ordenados],
        "custos": [x["custo"] for x in ordenados],
        "meses_ref": [x["mes_ref"] for x in ordenados],
        "tipos": [x["tipo"] for x in ordenados],
    }


# --- CÁLCULO TRIBUTÁRIO ENEL SP (POR DENTRO + BANDEIRAS TARIFÁRIAS) ---

def calcular_custo(consumo_kwh: float, config: dict) -> dict:
    tarifa = float(config.get("tarifa", 0.63))
    
    # Bandeira Tarifária (ANEEL / Enel SP)
    bandeira_tipo = str(config.get("bandeira_tipo", "verde")).lower().strip()
    if bandeira_tipo not in BANDEIRAS_TABELA:
        bandeira_tipo = "verde"
    info_bandeira = BANDEIRAS_TABELA[bandeira_tipo]
    
    # Verifica se há tarifa personalizada configurada para esta bandeira
    chave_tarifa = f"tarifa_bandeira_{bandeira_tipo}"
    if chave_tarifa in config and config[chave_tarifa] is not None:
        tarifa_bandeira = float(config[chave_tarifa])
    elif "tarifa_bandeira" in config and config["tarifa_bandeira"] is not None:
        tarifa_bandeira = float(config["tarifa_bandeira"])
    else:
        tarifa_bandeira = float(info_bandeira["tarifa"])
        
    # Faixas progressivas de ICMS SP (RICMS/SP - Classe Residencial B1):
    f1_lim = float(config.get("icms_faixa1_limite", 90.0))
    f1_aliq = float(config.get("icms_faixa1_aliquota", 0.0))
    f2_lim = float(config.get("icms_faixa2_limite", 200.0))
    f2_aliq = float(config.get("icms_faixa2_aliquota", 12.0))
    f3_aliq = float(config.get("icms_faixa3_aliquota", config.get("icms", 18.0)))
    if f3_aliq <= 0:
        f3_aliq = 18.0

    if consumo_kwh <= f1_lim:
        icms_pct = f1_aliq
        icms_faixa = f"Isento (até {f1_lim:g} kWh)" if f1_aliq == 0 else f"{f1_aliq:.1f}% (até {f1_lim:g} kWh)"
    elif consumo_kwh <= f2_lim:
        icms_pct = f2_aliq
        icms_faixa = f"{f2_aliq:.1f}% ({f1_lim+1:g} a {f2_lim:g} kWh)"
    else:
        icms_pct = f3_aliq
        icms_faixa = f"{f3_aliq:.1f}% (> {f2_lim:g} kWh)"

    pis_pct = float(config.get("pis", 0.9))

    cofins_pct = float(config.get("cofins", 4.2))

    cosip = float(config.get("cosip", 12.50))

    icms = icms_pct / 100.0

    pis = pis_pct / 100.0

    cofins = cofins_pct / 100.0

    bruto_energia = consumo_kwh * tarifa

    bruto_bandeira = consumo_kwh * tarifa_bandeira

    bruto_total = bruto_energia + bruto_bandeira

    fator_impostos = 1.0 - (icms + pis + cofins)

    if fator_impostos > 0 and consumo_kwh > 0:

        base_calc = bruto_total / fator_impostos

        val_icms = base_calc * icms

        val_pis = base_calc * pis

        val_cofins = base_calc * cofins

        total = base_calc + cosip

        val_bandeira_com_impostos = (bruto_bandeira / fator_impostos) if bruto_bandeira > 0 else 0.0

    else:

        base_calc = bruto_total

        val_icms = 0.0

        val_pis = 0.0

        val_cofins = 0.0

        val_bandeira_com_impostos = 0.0

        total = cosip if consumo_kwh > 0 else 0.0

    return {

        "consumo_kwh": round(consumo_kwh, 2),

        "tarifa": round(tarifa, 4),

        "tarifa_bandeira": round(tarifa_bandeira, 5),

        "bandeira_tipo": bandeira_tipo,

        "bandeira_nome": info_bandeira["nome"],

        "bandeira_cor": info_bandeira["cor"],

        "icms_pct": icms_pct,

        "icms_faixa": icms_faixa,

        "pis_pct": round(pis_pct, 2),

        "cofins_pct": round(cofins_pct, 2),
        
        "bruto": round(bruto_total, 2),

        "bruto_energia": round(bruto_energia, 2),

        "bruto_bandeira": round(bruto_bandeira, 2),

        "val_bandeira_com_impostos": round(val_bandeira_com_impostos, 2),

        "base_calc": round(base_calc, 2),

        "val_icms": round(val_icms, 2),

        "val_pis": round(val_pis, 2),

        "val_cofins": round(val_cofins, 2),

        "cosip": round(cosip, 2),

        "total": round(total, 2)

    }


# --- PROCESSAMENTO E RETOMADA CONTÍNUA DE LEITURAS ---

def processar_leitura(pulsos: float):

    for tentativa in range(3):
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            # Guarda o último número bruto de pulsos enviado pelo ESP32
            cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('ultimo_pulsos_esp', ?)", (pulsos,))

            # Busca a referência de pulsos no início do ciclo
            cursor.execute("SELECT valor FROM configuracoes WHERE chave='pulsos_iniciais_ciclo'")
            row_p_ini = cursor.fetchone()
            pulsos_iniciais = row_p_ini[0] if row_p_ini else -1.0

            # Se é a primeira leitura ou se o ESP32 resetou para menor que a base:
            if pulsos_iniciais < 0 or pulsos < pulsos_iniciais:
                pulsos_iniciais = pulsos
                cursor.execute("INSERT OR REPLACE INTO configuracoes (chave, valor) VALUES ('pulsos_iniciais_ciclo', ?)", (pulsos_iniciais,))

            # Busca a Leitura Inicial Física do medidor
            cursor.execute("SELECT valor FROM configuracoes WHERE chave='leitura_inicial'")
            row_l_ini = cursor.fetchone()
            leitura_inicial = row_l_ini[0] if row_l_ini else 2504.0

            # Consumo acumulado no ciclo ATUAL = (Pulsos Atuais - Pulsos no Início do Ciclo) / 800 (DDS238-4 com 800 imp/kWh)
            pulsos_novos = max(0.0, pulsos - pulsos_iniciais)
            consumo_kwh_ciclo = pulsos_novos / 800.0

            # Leitura Física Real Atual no Visor = Leitura Inicial + Consumo do Ciclo
            kwh_total = round(leitura_inicial + consumo_kwh_ciclo, 3)

            # Verifica último registro gravado no histórico
            cursor.execute("SELECT timestamp, kwh FROM historico_consumo ORDER BY id DESC LIMIT 1")
            row_last = cursor.fetchone()
            agora = datetime.now()
            agora_str = agora.strftime("%Y-%m-%d %H:%M:%S")

            if row_last:
                try:
                    ultimo_tempo = datetime.strptime(row_last[0], "%Y-%m-%d %H:%M:%S")
                except Exception:
                    try:
                        ultimo_tempo = datetime.fromisoformat(row_last[0])
                    except Exception:
                        ultimo_tempo = agora

                ultimo_kwh = float(row_last[1])
                delta_tempo = (agora - ultimo_tempo).total_seconds()
                delta_kwh = kwh_total - ultimo_kwh

                # RETOMADA INTELIGENTE:
                # Se o App ou o ESP32 ficaram offline (> 10 minutos) e acumularam consumo durante a queda:
                # Preenche o intervalo interpolando suavemente a cada 30 minutos para que o histórico
                # e os gráficos diários/horários reflitam o consumo contínuo ocorrido durante a ausência.
                if delta_tempo > 600 and delta_kwh > 0.001:
                    passos = max(1, int(delta_tempo // 1800))
                    if passos > 1:
                        kwh_passo = delta_kwh / passos
                        seg_passo = delta_tempo / passos
                        for i in range(1, passos):
                            t_interp = ultimo_tempo + timedelta(seconds=i * seg_passo)
                            k_interp = round(ultimo_kwh + i * kwh_passo, 3)
                            cursor.execute(
                                "INSERT INTO historico_consumo (timestamp, kwh) VALUES (?, ?)",
                                (t_interp.strftime("%Y-%m-%d %H:%M:%S"), k_interp),
                            )

                # Evita poluir o banco gravando registros redundantes a cada heartbeat se o consumo não mudou
                if delta_kwh <= 0.0001 and delta_tempo < 300:
                    conn.commit()
                    return

            cursor.execute("INSERT INTO historico_consumo (timestamp, kwh) VALUES (?, ?)", (agora_str, kwh_total))
            conn.commit()
            return

        except sqlite3.OperationalError as e:
            if "locked" in str(e).lower() and tentativa < 2:
                time.sleep(0.25 * (tentativa + 1))
                continue
            print(f"Erro no processamento da leitura: {e}")
            return

        except Exception as e:
            print(f"Erro no processamento da leitura: {e}")
            return

        finally:
            conn.close()


"""Linha de comando: login, grupos, verificar, importar, relatorio, logout, monitor."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import getpass
import logging
import os
import sys
import time
from datetime import datetime

from telethon import functions

from . import __version__
from .config import load_config
from .db import conectar
from .produtos_bot import efetivos
from .grupos import resolver_grupos
from .logs import setup_logging
from .settings import ConfigError, Settings, load_settings, secure_dir
from .telegram import (
    ReadOnlyViolation,
    build_client,
    listar_dialogos,
    listar_topicos,
    proteger_sessao,
    session_file,
)

log = logging.getLogger("promo_monitor")


class NaoLogado(Exception):
    pass


async def _cliente_logado(settings: Settings, *, receive_updates: bool = False):
    if not session_file(settings).exists():
        raise NaoLogado()
    client = build_client(settings, receive_updates=receive_updates)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise NaoLogado()
    return client


# --------------------------------------------------------------------- login
async def cmd_login(settings: Settings, _args) -> int:
    if not sys.stdin.isatty():
        print("O login é interativo. Use: docker compose run --rm app login", file=sys.stderr)
        return 2

    client = build_client(settings)
    try:
        await client.connect()
        if await client.is_user_authorized():
            me = await client.get_me()
            print(f"Já está logado como {me.first_name or ''} (@{me.username or '-'}).")
        else:
            print("Login no Telegram (uma única vez por máquina).")
            print("O código chega no app do Telegram, não por SMS, na maioria dos casos.\n")
            await client.start(
                phone=lambda: input("Telefone em formato internacional (ex.: +5511999999999): ").strip(),
                code_callback=lambda: input("Código recebido: ").strip(),
                password=lambda: getpass.getpass("Senha da verificação em duas etapas: "),
            )
            me = await client.get_me()
            if me.bot:
                print("Use uma conta de usuário, não um bot.", file=sys.stderr)
                await client.log_out()
                return 2
            print(f"\nLogado como {me.first_name or ''} (@{me.username or '-'}).")

        pwd = await client(functions.account.GetPasswordRequest())
        if not pwd.has_password:
            print(
                "\nATENÇÃO: sua conta não tem verificação em duas etapas. Ative em "
                "Telegram > Configurações > Privacidade e Segurança > Verificação em duas etapas."
            )
        print(
            f"\nSessão salva em data/sessions/{settings.session_name}.session "
            "(permissão 600). Esse arquivo dá acesso TOTAL à conta: nunca compartilhe."
        )
        return 0
    finally:
        await client.disconnect()
        proteger_sessao(settings)


# -------------------------------------------------------------------- grupos
async def cmd_grupos(settings: Settings, args) -> int:
    client = await _cliente_logado(settings)
    try:
        dialogos = await listar_dialogos(client)
        topicos = {}
        for d in dialogos:
            if d.forum:
                try:
                    topicos[d.peer_id] = await listar_topicos(client, d.peer_id)
                except ReadOnlyViolation:
                    raise
                except Exception as e:  # noqa: BLE001 — tópicos são só informativos
                    log.warning("Não consegui listar os tópicos de %s: %s", d.titulo, type(e).__name__)
    finally:
        await client.disconnect()

    dialogos.sort(key=lambda d: (d.tipo, d.titulo.lower()))
    if args.yaml:
        print("grupos:")
        for d in dialogos:
            titulo = d.titulo.replace("\n", " ")
            print(f"  # - {d.peer_id}   # {d.tipo}: {titulo}")
            if d.peer_id in topicos:
                print(f"  #   (fórum) para ler só alguns tópicos, use no lugar da linha acima:")
                print(f"  # - grupo: {d.peer_id}")
                print("  #   topicos:")
                for tid, nome in topicos[d.peer_id]:
                    print(f"  #     - {tid:<8} # {nome}")
        print("\n# Descomente (tire o '#' do início) as linhas dos grupos que quer monitorar.")
        return 0

    if not dialogos:
        print("Nenhum grupo ou canal encontrado nesta conta.")
        return 0
    w_id = max(len(str(d.peer_id)) for d in dialogos)
    w_user = max(len(d.username or "-") + 1 for d in dialogos)
    print(f"{'TIPO':<10}  {'ID':<{w_id}}  {'USERNAME':<{w_user}}  NOME")
    for d in dialogos:
        user = f"@{d.username}" if d.username else "-"
        forum = "  [fórum]" if d.forum else ""
        print(f"{d.tipo:<10}  {d.peer_id:<{w_id}}  {user:<{w_user}}  {d.titulo}{forum}")
        for tid, nome in topicos.get(d.peer_id, []):
            print(f"{'':<10}  {'':<{w_id}}  {'':<{w_user}}    └ tópico {tid}: {nome}")
    print(f"\n{len(dialogos)} grupos/canais. Copie o ID (ou @username) para 'grupos:' no config.yaml.")
    if topicos:
        print("Em fóruns, para ler só alguns tópicos use:  - grupo: <ID>  +  topicos: [<id>, ...]")
    print("Dica: 'grupos --yaml' gera o bloco pronto para colar.")
    return 0


# ----------------------------------------------------------------- verificar
async def _grupos_da_config(settings: Settings, cfg, client, *, mostrar: bool):
    dialogos = await listar_dialogos(client)
    ok, erros = resolver_grupos(cfg.grupos, dialogos)
    problemas = len(erros)
    if mostrar:
        print("\nGrupos da config:")
    for g, d in ok:
        extra = ""
        if g.topicos:
            existentes = dict(await listar_topicos(client, d.peer_id))
            faltando = [t for t in g.topicos if t not in existentes]
            if faltando:
                problemas += 1
                print(f"  ✗ {g.ref!r} ({d.titulo}): tópico(s) inexistente(s): {faltando}")
                continue
            extra = " · tópicos: " + ", ".join(f"{t} {existentes[t]}" for t in g.topicos)
        if mostrar:
            print(f"  ✓ {g.ref!r} → {d.titulo} [{d.tipo}, {d.peer_id}]{extra}")
    for g, motivo in erros:
        print(f"  ✗ {g.ref!r}: {motivo}")
    return ok, problemas


async def cmd_verificar(settings: Settings, _args) -> int:
    cfg = load_config(settings.config_path)
    print(f"config.yaml OK: {len(cfg.grupos)} grupo(s), {len(cfg.produtos)} produto(s).")

    problemas = 0
    if not cfg.grupos:
        print("  ! Nenhum grupo em 'grupos:'.")
        problemas += 1
    if not cfg.produtos:
        print("  ! Nenhum produto em 'produtos:'.")
    if cfg.notificacao.chat_id is None:
        print("  - notificacao.chat_id vazio (necessário a partir da etapa 3).")
    if not settings.bot_token:
        print("  - TG_BOT_TOKEN vazio (necessário a partir da etapa 3).")
    if cfg.ia.habilitada and not settings.openrouter_api_key:
        print("  ! ia.habilitada = true, mas OPENROUTER_API_KEY está vazio.")
        problemas += 1
    if cfg.ia.habilitada and not cfg.ia.modelos:
        print("  ! ia.habilitada = true, mas ia.modelos está vazio.")
        problemas += 1

    client = await _cliente_logado(settings)
    try:
        me = await client.get_me()
        print(f"\nConta: {me.first_name or ''} (@{me.username or '-'}) · seu ID numérico: {me.id}")
        if cfg.notificacao.chat_id is None:
            print(f"  → para receber os alertas, coloque em config.yaml:  notificacao.chat_id: {me.id}")
        elif cfg.notificacao.chat_id != me.id:
            print("  ! notificacao.chat_id é diferente do ID desta conta (ok se for de propósito).")
        _ok, p = await _grupos_da_config(settings, cfg, client, mostrar=True)
        problemas += p
    finally:
        await client.disconnect()

    print("\nTudo certo." if problemas == 0 else f"\n{problemas} problema(s) encontrado(s).")
    return 0 if problemas == 0 else 1


# ------------------------------------------------------------------ importar
async def cmd_importar(settings: Settings, args) -> int:
    from .importador import importar

    cfg = load_config(settings.config_path)
    client = await _cliente_logado(settings)
    conn = conectar(settings.data_dir)
    try:
        ok, problemas = await _grupos_da_config(settings, cfg, client, mostrar=False)
        if problemas:
            print("Corrija os grupos acima (veja 'verificar'); importando os demais.\n")
        await importar(client, conn, ok, args.dias)
    finally:
        await client.disconnect()
        conn.close()
    print("\nPróximo passo: docker compose run --rm app relatorio")
    return 0


# ----------------------------------------------------------------- relatorio
async def cmd_relatorio(settings: Settings, args) -> int:
    from .relatorio import gerar

    cfg = load_config(settings.config_path)
    conn = conectar(settings.data_dir)
    try:
        cfg = efetivos(conn, cfg)
        if not cfg.produtos:
            raise ConfigError("nenhum produto (nem no config.yaml, nem cadastrado pelo bot).")
        ok = _grupos_locais(conn, cfg)
        texto = gerar(conn, cfg, ok, args.dias, todos=args.todos)
    finally:
        conn.close()
    print(texto)
    pasta = settings.data_dir / "relatorios"
    pasta.mkdir(exist_ok=True)
    arq = pasta / f"validacao-{datetime.now():%Y%m%d-%H%M}.txt"
    arq.write_text(texto, encoding="utf-8")
    print(f"Relatório salvo em data/relatorios/{arq.name}")
    return 0


# ----------------------------------------------------------------------- IA
def _checar_ia(settings: Settings, cfg, modelos=None) -> None:
    if not settings.openrouter_api_key:
        raise ConfigError("OPENROUTER_API_KEY vazio no .env.")
    if not (modelos or cfg.ia.modelos):
        raise ConfigError("ia.modelos vazio no config.yaml (IDs ':free' do OpenRouter).")


def _grupos_locais(conn, cfg) -> list:
    """Grupos da config casados com os já importados (tabela chats), sem usar o Telegram.

    Assim relatorio/classificar/testar-ia rodam com o monitor ligado (que segura a sessão).
    """
    from .grupos import Dialogo

    dialogos = [
        Dialogo(r["chat_id"], r["titulo"], r["username"], "?", bool(r["forum"]))
        for r in conn.execute("SELECT * FROM chats")
    ]
    ok, erros = resolver_grupos(cfg.grupos, dialogos)
    if erros:
        print(f"Aviso: {len(erros)} grupo(s) da config ainda não importado(s); rode 'importar'.", file=sys.stderr)
    return ok


async def cmd_classificar(settings: Settings, args) -> int:
    from .classificador import classificar_historico

    cfg = load_config(settings.config_path)
    _checar_ia(settings, cfg)
    conn = conectar(settings.data_dir)
    try:
        cfg = efetivos(conn, cfg)
        ok = _grupos_locais(conn, cfg)
        r = await asyncio.to_thread(
            classificar_historico, conn, cfg, ok, args.dias, settings.openrouter_api_key, args.max
        )
    finally:
        conn.close()
    falhas = f" · lotes com falha: {r['falhas']}" if r["falhas"] else ""
    print(
        f"\nTextos distintos citando produtos: {r['total']} · já classificados antes: {r['ja_tinha']}\n"
        f"Classificados agora: {r['classificadas']} em {r['requisicoes']} requisição(ões){falhas}\n"
        f"Faltam: {r['restantes']} · cota livre para histórico hoje: {r['cota_livre']}"
    )
    if r["parou"]:
        print(f"Parou: {r['parou']}.")
    if r["restantes"]:
        print("Rode 'classificar' de novo (amanhã, se a cota acabou) para continuar.")
    print("Próximo passo: docker compose run --rm app relatorio")
    return 0


async def cmd_testar_ia(settings: Settings, args) -> int:
    """Mesmo lote para cada modelo, lado a lado. Não grava no cache."""
    from .classificador import pendentes, resumo_classificacao
    from .ia import Cota, IAErro, classificar, uso_remoto
    from .relatorio import _parcelado, brl

    cfg = load_config(settings.config_path)
    modelos = args.modelos or list(cfg.ia.modelos)
    _checar_ia(settings, cfg, modelos)
    conn = conectar(settings.data_dir)
    try:
        cfg = efetivos(conn, cfg)
        ok = _grupos_locais(conn, cfg)
        cota = Cota(conn, cfg.ia)
        cota.ajustar(await asyncio.to_thread(uso_remoto, settings.openrouter_api_key))
        if cota.livre_historico() < len(modelos):
            print(f"Cota livre para histórico hoje: {cota.livre_historico()}; precisa de {len(modelos)}.")
            return 1
        _total, todos = pendentes(conn, cfg, ok, args.dias)
        # amostra variada do primeiro produto: espalhada pela lista (alertas e não alertas)
        todos = [v for v in todos if v.produto.nome == todos[0].produto.nome] if todos else []
        n = min(args.lote, len(todos))
        if not n:
            print("Nenhuma mensagem pendente para testar (todas já classificadas?).")
            return 1
        passo = len(todos) / n
        amostra = [todos[int(i * passo)] for i in range(n)]
        textos = {i: v.texto for i, v in enumerate(amostra, 1)}

        respostas = {}
        for m in modelos:
            t0 = time.monotonic()
            try:
                _m, out = await asyncio.to_thread(
                    classificar, settings.openrouter_api_key, [m], amostra[0].produto, textos, cota
                )
                respostas[m] = (out, time.monotonic() - t0, "")
            except IAErro as e:
                respostas[m] = ({}, time.monotonic() - t0, str(e))
    finally:
        conn.close()

    L = [f"Teste de modelos — produto: {amostra[0].produto.nome} · {n} mensagens", ""]
    for i, m in enumerate(modelos):
        out, dt, erro = respostas[m]
        L.append(f"  M{i + 1} = {m}: {len(out)}/{n} respostas válidas em {dt:.0f}s {('ERRO: ' + erro) if erro else ''}")
    for k, v in textos.items():
        r = amostra[k - 1].regras
        L += ["", "-" * 100, v.strip()[:600], "",
              f"  regras: {'alerta' if r.dentro_do_limite else 'não alerta'} · à vista {brl(r.preco_avista)} · parcelado {_parcelado(r)}"]
        for i, m in enumerate(modelos):
            c = respostas[m][0].get(k)
            L.append(f"  M{i + 1}: {resumo_classificacao(c) if c else '(sem resposta)'}" + (f" — {c.motivo}" if c else ""))
    texto = "\n".join(L) + "\n"
    print(texto)
    pasta = settings.data_dir / "relatorios"
    pasta.mkdir(exist_ok=True)
    arq = pasta / f"teste-ia-{datetime.now():%Y%m%d-%H%M}.txt"
    arq.write_text(texto, encoding="utf-8")
    print(f"Salvo em data/relatorios/{arq.name}")
    return 0


# -------------------------------------------------------------------- backup
async def cmd_backup(settings: Settings, _args) -> int:
    from .backup import existentes, fazer_backup

    if not (settings.data_dir / "promo.db").exists():
        print("Ainda não há banco (data/promo.db) para copiar.")
        return 1
    destino = await asyncio.to_thread(fazer_backup, settings.data_dir)
    print(f"Backup salvo em data/backups/{destino.name}.")
    print("Backups guardados: " + ", ".join(f.name for f in existentes(settings.data_dir)))
    return 0


# -------------------------------------------------------------------- logout
async def cmd_logout(settings: Settings, _args) -> int:
    try:
        client = await _cliente_logado(settings)
    except NaoLogado:
        print("Não há sessão ativa.")
        return 0
    if input("Encerrar a sessão e apagar o arquivo de sessão? [s/N] ").strip().lower() != "s":
        print("Cancelado.")
        return 1
    await client.log_out()  # encerra no Telegram e apaga o arquivo local
    print("Sessão encerrada.")
    return 0


# ------------------------------------------------------------------- monitor
def _bot(settings: Settings, cfg):
    from .bot import Bot

    if not settings.bot_token:
        raise ConfigError("TG_BOT_TOKEN vazio no .env (crie o bot no @BotFather).")
    if cfg.notificacao.chat_id is None:
        raise ConfigError("notificacao.chat_id vazio no config.yaml ('verificar' mostra o seu ID).")
    return Bot(settings.bot_token, cfg.notificacao.chat_id)


async def cmd_monitor(settings: Settings, _args) -> int:
    from .bot import BotErro
    from .historico import reconstruir_se_preciso
    from .monitor import Monitor

    cfg_base = load_config(settings.config_path)
    bot = _bot(settings, cfg_base)
    try:
        nome_bot = await bot.verificar()
    except BotErro as e:
        log.error("O bot não respondeu (%s). Confira TG_BOT_TOKEN.", e)
        return 2
    client = await _cliente_logado(settings, receive_updates=True)
    conn = conectar(settings.data_dir)
    try:
        cfg = efetivos(conn, cfg_base)
        if not cfg.produtos:
            log.warning("Nenhum produto ainda: cadastre pelo bot (/novo) ou em 'produtos:' no config.yaml.")
        ok, problemas = await _grupos_da_config(settings, cfg, client, mostrar=False)
        if problemas:
            log.warning("%d grupo(s) da config com problema (veja 'verificar'); seguindo com os demais.", problemas)
        await asyncio.to_thread(reconstruir_se_preciso, conn, cfg, ok)
        log.info("Bot @%s pronto; alertas vão para o chat_id configurado.", nome_bot)
        ia_txt = "IA: desligada (alerta só pelas regras)"
        if cfg.ia.habilitada and settings.openrouter_api_key and cfg.ia.modelos:
            from .ia import Cota, uso_remoto

            cota = Cota(conn, cfg.ia)
            cota.ajustar(await asyncio.to_thread(uso_remoto, settings.openrouter_api_key))
            ia_txt = f"IA: ligada para ofertas duvidosas ({cota.livre_total()} consultas livres hoje)"
        log.info(ia_txt)
        try:
            await bot.texto(
                f"✅ Monitor ligado: {len(ok)} grupos · produtos: "
                + (", ".join(p.nome for p in cfg.produtos) or "nenhum") + f"\n{ia_txt}"
                + "\nMande /ajuda para gerenciar os produtos por aqui."
            )
        except BotErro as e:
            log.error("Não consegui mandar mensagem pelo bot (%s). Você já abriu o bot e tocou em Iniciar?", e)
            return 2
        mon = Monitor(client, conn, cfg, ok, bot, settings.openrouter_api_key, settings.data_dir,
                      ouvir_comandos=True)
        mon.cfg_base = cfg_base
        await mon.rodar()
    finally:
        await client.disconnect()
        conn.close()
    return 0


async def cmd_testar_bot(settings: Settings, _args) -> int:
    """Manda um alerta de exemplo com a oferta mais recente do histórico (marcado [TESTE])."""
    from .historico import menores, reconstruir_se_preciso
    from .monitor import enviar_alerta
    from .regras import Ocorrencia

    cfg = load_config(settings.config_path)
    bot = _bot(settings, cfg)
    client = await _cliente_logado(settings)
    conn = conectar(settings.data_dir)
    try:
        cfg = efetivos(conn, cfg)
        ok, _ = await _grupos_da_config(settings, cfg, client, mostrar=False)
        await asyncio.to_thread(reconstruir_se_preciso, conn, cfg, ok)
        por_chat = {d.peer_id: d for _g, d in ok}
        for p in cfg.produtos:
            r = conn.execute(
                "SELECT * FROM ocorrencias WHERE produto = ? AND preco_avista IS NOT NULL "
                "ORDER BY data DESC LIMIT 1", (p.nome,)
            ).fetchone()
            if not r or r["chat_id"] not in por_chat:
                print(f"{p.nome}: nenhuma oferta no histórico para usar de exemplo.")
                continue
            d = por_chat[r["chat_id"]]
            msg = await client.get_messages(await client.get_input_entity(d.peer_id), ids=r["msg_id"])
            if msg is None:
                print(f"{p.nome}: a mensagem de exemplo não existe mais no grupo.")
                continue
            oc = Ocorrencia(p.nome, r["preco_avista"], r["parcelas"], r["valor_parcela"], r["parcelado_total"],
                            None if r["sem_juros"] is None else bool(r["sem_juros"]), True)
            m_av, m_pa = menores(conn, p.nome, sem=(r["chat_id"], r["msg_id"]))
            await enviar_alerta(bot, client, p, oc, d, msg, m_av, m_pa, teste=True)
            print(f"{p.nome}: alerta de teste enviado (oferta mais recente do histórico, {d.titulo}).")
    finally:
        await client.disconnect()
        conn.close()
    return 0


COMANDOS = {
    "login": (cmd_login, "faz login na conta do Telegram (interativo, uma vez)"),
    "grupos": (cmd_grupos, "lista grupos/canais da conta com ID, para montar a config"),
    "verificar": (cmd_verificar, "valida o config.yaml e confere se a conta participa dos grupos"),
    "importar": (cmd_importar, "importa o histórico dos grupos da config (retomável)"),
    "relatorio": (cmd_relatorio, "relatório de validação: o que teria sido encontrado no histórico"),
    "classificar": (cmd_classificar, "IA: classifica o histórico em lotes (usa a cota diária grátis)"),
    "testar-ia": (cmd_testar_ia, "IA: compara modelos com o mesmo lote de mensagens reais"),
    "backup": (cmd_backup, "copia o banco agora para data/backups (o monitor já faz 1x por dia)"),
    "logout": (cmd_logout, "encerra a sessão no Telegram e apaga o arquivo de sessão"),
    "monitor": (cmd_monitor, "monitor em tempo real: alerta pelo bot (use com docker compose up -d)"),
    "testar-bot": (cmd_testar_bot, "manda pelo bot um alerta de exemplo, com uma oferta do histórico"),
}


# Comandos que não usam a sessão do Telegram (rodam com o monitor ligado).
SEM_SESSAO = {"relatorio", "classificar", "testar-ia", "backup"}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="promo-monitor",
        description="Monitor de promoções do Telegram (somente leitura).",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("-v", "--verbose", action="store_true", help="log detalhado")
    sub = p.add_subparsers(dest="comando", metavar="COMANDO")
    for nome, (_fn, ajuda) in COMANDOS.items():
        sp = sub.add_parser(nome, help=ajuda, description=ajuda)
        if nome == "grupos":
            sp.add_argument("--yaml", action="store_true", help="saída pronta para colar no config.yaml")
        if nome in ("importar", "relatorio", "classificar", "testar-ia"):
            sp.add_argument("--dias", type=int, default=90, help="quantos dias para trás (padrão: 90)")
        if nome == "relatorio":
            sp.add_argument("--todos", action="store_true", help="lista todas as ocorrências")
        if nome == "classificar":
            sp.add_argument("--max", type=int, default=None, help="no máximo N requisições nesta execução")
        if nome == "testar-ia":
            sp.add_argument("--modelos", nargs="+", help="IDs dos modelos (padrão: ia.modelos da config)")
            sp.add_argument("--lote", type=int, default=20, help="quantas mensagens (padrão: 20)")
    return p


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)  # tudo que o app criar (sessão, banco, logs) nasce 600/700
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.comando:
        parser.print_help()
        return 2

    try:
        settings = load_settings()
    except ConfigError as e:
        print(f"Erro de configuração: {e}", file=sys.stderr)
        return 2
    secure_dir(settings.data_dir)
    secure_dir(settings.sessions_dir)

    # Uma sessão do Telegram não pode ser usada por dois processos ao mesmo tempo
    # (o arquivo de sessão é SQLite: um fica esperando o outro).
    if args.comando not in SEM_SESSAO:
        trava = open(settings.sessions_dir / f"{settings.session_name}.lock", "w")  # noqa: SIM115
        try:
            fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(
                "Outro comando já está usando a sessão do Telegram (ex.: 'importar' ou o monitor). "
                "Espere ele terminar ou pare o monitor antes (docker compose stop).",
                file=sys.stderr,
            )
            return 4

    # Comandos interativos/curtos só logam no console; o monitor também em arquivo.
    setup_logging(
        settings.logs_dir if args.comando in ("monitor", "importar", "classificar") else None,
        logging.DEBUG if args.verbose else logging.INFO,
    )

    fn = COMANDOS[args.comando][0]
    try:
        return asyncio.run(fn(settings, args))
    except NaoLogado:
        print(
            "Não há sessão do Telegram. Faça login primeiro: docker compose run --rm app login",
            file=sys.stderr,
        )
        return 2
    except ConfigError as e:
        print(f"Erro de configuração: {e}", file=sys.stderr)
        return 2
    except ReadOnlyViolation as e:
        log.critical("%s — abortado por segurança.", e)
        return 3
    except (KeyboardInterrupt, EOFError):
        print("\nInterrompido.", file=sys.stderr)
        return 130

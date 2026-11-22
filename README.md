# promo-monitor

Monitora grupos/canais de promoção do Telegram **em que você já participa** e avisa, por um bot
seu, quando aparece um produto da sua lista dentro do preço. Guarda histórico para responder
"qual foi o menor preço nos últimos 90 dias".

> **Status:** em desenvolvimento — etapa 2 (importação de histórico e relatório de validação
> só com regras). Alertas em tempo real e IA chegam nas próximas etapas.

**Somente leitura.** O app usa a sua conta só para *ler* os grupos listados na config. Ele nunca
envia, encaminha, reage, marca como lido, entra ou sai de grupos — isso é garantido por uma trava
no código (`src/promo_monitor/telegram.py`) que bloqueia qualquer requisição que não seja de leitura.

## Requisitos

- Docker com o plugin `docker compose`.
- `api_id` e `api_hash` da sua conta: entre em <https://my.telegram.org> → *API development tools*
  → crie um app (nome e descrição quaisquer).

## Primeiros passos

```bash
git clone <este repositório> && cd promo-monitor

cp .env.example .env && chmod 600 .env     # preencha TG_API_ID e TG_API_HASH
cp config.example.yaml config.yaml          # obrigatório existir antes de rodar
mkdir -p data && chmod 700 data
id -u; id -g                                # se não for 1000/1000, ajuste APP_UID/APP_GID no .env

docker compose build
docker compose run --rm app login           # interativo: telefone, código e senha 2FA
docker compose run --rm app grupos          # lista grupos/canais com ID
docker compose run --rm app grupos --yaml   # bloco pronto para colar em config.yaml
docker compose run --rm app verificar       # valida config.yaml e os grupos
docker compose run --rm app importar        # baixa os últimos 90 dias (retomável)
docker compose run --rm app relatorio       # o que teria sido encontrado no histórico
```

Comandos disponíveis: `login`, `grupos`, `verificar`, `importar [--dias N]`,
`relatorio [--dias N] [--todos]`, `logout` (encerra a sessão no Telegram e apaga o arquivo local).

Supergrupos com tópicos (fórum): o comando `grupos` lista os tópicos. Para ler só alguns:

```yaml
grupos:
  - grupo: -1009876543210
    topicos: [1, 245]   # 1 = "Geral"
``` Ainda **não** use `docker compose up -d`: o monitor em tempo real é da
etapa 3.

## Segurança — leia

- O arquivo `data/sessions/*.session` dá **acesso total** à sua conta do Telegram. Ele fica só em
  `data/` (permissão 600), nunca vai para o git nem para a imagem Docker.
- `.env`, `config.yaml`, `data/` e `*.session` estão no `.gitignore`. Para quem for contribuir:
  `pip install pre-commit && pre-commit install` ativa o gitleaks e um bloqueio desses arquivos.
- Ative a **verificação em duas etapas** no Telegram. Para isolamento máximo, use uma conta
  secundária que só participe dos grupos de promoção.
- Use sessões diferentes em cada máquina (`TG_SESSION_NAME`); não copie a mesma sessão para duas
  máquinas rodando ao mesmo tempo.
- Suspeita de vazamento? Telegram → Configurações → Dispositivos → encerre a sessão
  **promo-monitor**; revogue o token do bot no @BotFather; apague a chave no OpenRouter.
- O container roda sem root, com sistema de arquivos somente leitura, sem capabilities e sem
  nenhuma porta publicada.

## Desenvolvimento

```bash
docker compose build
docker run --rm --entrypoint python -v "$PWD/tests:/app/tests:ro" \
  -v "$PWD/config.example.yaml:/app/config.example.yaml:ro" -w /app \
  promo-monitor:local -m unittest discover -s tests -t . -v
```

Dependências: `requirements.in` (diretas) → `requirements.txt` (versões e hashes fixos, gerado
com `pip-compile --generate-hashes`).

## Licença

MIT.

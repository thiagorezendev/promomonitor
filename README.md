# promo-monitor

[![CI](https://github.com/thiagorezendev/promomonitor/actions/workflows/ci.yml/badge.svg)](https://github.com/thiagorezendev/promomonitor/actions/workflows/ci.yml)
[![Licença: MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-blue.svg)](LICENSE)

Monitora grupos e canais de promoção do Telegram **em que você já participa** e avisa, por um bot
seu, quando aparece um produto da sua lista dentro do preço que você quer pagar.

- **Alerta em tempo real** com o preço à vista, o parcelado, o grupo, a mensagem original (com
  foto e links) e o **menor preço dos últimos 90 dias** para comparar.
- **Histórico:** importa os últimos 90 dias dos grupos e responde "qual foi o menor preço desse
  produto, quando e em qual grupo".
- **Entende variantes:** "S25" não é "S25 Ultra", "S25 FE" nem capinha de S25. Regras primeiro;
  IA gratuita (opcional) só para os casos duvidosos.
- **Custo zero:** roda no seu próprio computador ou num servidor gratuito (Oracle Cloud Free Tier,
  1 GB de RAM), com Docker.

**Somente leitura.** O app usa a sua conta só para *ler* os grupos listados na config. Ele nunca
envia, encaminha, reage, marca como lido, entra ou sai de grupos — uma trava no código
(`src/promo_monitor/telegram.py`) bloqueia qualquer requisição que não seja de leitura. Quem manda
os alertas é um bot seu, só para você.

> ⚠️ **Aviso de uso.** Use com a sua própria conta, nos grupos em que você já está, e só para
> receber alertas. Não use para spam nem para coletar dados de outras pessoas. Grupos de promoção
> às vezes têm **links falsos** (golpes): o app repassa os links como vieram, sem abrir nem
> verificar. Confira o site antes de comprar. Respeite os
> [Termos de Uso da API do Telegram](https://core.telegram.org/api/terms); use por sua conta e risco.

## Por que não um alerta por palavra-chave?

Um alerta comum avisa sempre que a palavra aparece. Em grupos de promoção isso gera mais ruído
do que ajuda. Exemplos com um produto `"S25"` e limite de R$ 3.500:

| Anúncio | Alerta por palavra-chave | promo-monitor |
|---|---|---|
| "Capinha para Galaxy S25 — R$ 29" | avisa | ignora (acessório) |
| "Galaxy S25 FE por R$ 2.799" | avisa | ignora (outra variante) |
| "Galaxy S25 em 12x de R$ 299" | avisa, e "R$ 299" parece ótimo | entende 12 × R$ 299 = R$ 3.588 parcelado |
| "Galaxy S25 por R$ 3.299 no PIX" | avisa | **avisa**, com o menor preço dos últimos 90 dias |
| A mesma oferta em 10 grupos | 10 avisos | 1 aviso |

## Como funciona

```
grupos do Telegram ──(sua conta, só leitura)──▶ monitor ──▶ regras ──▶ IA (só se duvidoso)
                                                   │                          │
                                                   ▼                          ▼
                                           SQLite (histórico)     bot próprio ──▶ você
```

1. O monitor recebe cada mensagem nova dos grupos da config e guarda no histórico.
2. As **regras** procuram os produtos (com variantes e acessórios excluídos) e extraem preço à
   vista e parcelado.
3. Oferta clara e dentro do limite → **alerta na hora**. Oferta duvidosa → a IA confirma em até
   12 s; se ela falhar, o alerta sai pelas regras, marcado "não confirmado".
4. A mesma oferta repostada em vários grupos gera **um** alerta só. Se ela voltar a aparecer
   depois de 1 hora (ajustável em `notificacao.repetir_apos_minutos`), você é avisado de novo.

## Requisitos

- Docker com o plugin `docker compose`.
- `api_id` e `api_hash` da sua conta: entre em <https://my.telegram.org> → *API development tools*
  → crie um app (nome e descrição quaisquer). Trate o `api_hash` como senha.
- Um bot do Telegram para os alertas (criado no [@BotFather](https://t.me/BotFather), grátis).
- Opcional: uma chave do [OpenRouter](https://openrouter.ai) para a IA gratuita.

### Onde rodar: seu computador ou um servidor

**Não é preciso servidor na nuvem.** Qualquer computador com Docker serve: Linux, Windows (com
[Docker Desktop](https://docs.docker.com/desktop/); rode os comandos da Instalação num terminal do
WSL/Ubuntu) ou Mac. A única condição é que ele fique **ligado e conectado à internet** enquanto você
quer receber alertas.

- Desative a suspensão/hibernação automática do computador; com ele dormindo, o monitor para.
- Se o computador desligar ou perder a conexão, nada se perde: ao voltar, o monitor busca as
  mensagens que chegaram nesse tempo, guarda no histórico e alerta as ofertas de até 3 horas atrás.
- O container volta sozinho depois de reiniciar o computador, desde que o Docker também inicie
  junto (no Docker Desktop: *Settings → General → Start Docker Desktop when you sign in*).
- Consumo baixo: o container é limitado a 384 MB de RAM e fica quase sempre parado esperando
  mensagens.

Testado em Linux x86 (computador e servidor). Em Mac com chip Apple (ARM) deve funcionar, mas não
foi testado.

Quer deixar ligado 24 h sem depender do seu computador? Veja
[Rodando num servidor grátis](#rodando-num-servidor-grátis-oracle-cloud).

## Instalação

```bash
git clone https://github.com/thiagorezendev/promomonitor.git && cd promomonitor

cp .env.example .env && chmod 600 .env     # preencha TG_API_ID e TG_API_HASH
cp config.example.yaml config.yaml          # obrigatório existir antes de rodar
mkdir -p data && chmod 700 data
id -u; id -g                                # se não for 1000/1000, ajuste APP_UID/APP_GID no .env

docker compose build
docker compose run --rm app login           # interativo: telefone, código e senha 2FA
docker compose run --rm app grupos --yaml   # lista seus grupos/canais, pronto para colar
```

Cole os grupos que quer monitorar em `config.yaml` (veja abaixo) e confira:

```bash
docker compose run --rm app verificar       # valida a config, os grupos e mostra o seu ID
```

## Configuração (`config.yaml`)

### Grupos

```yaml
grupos:                        # @username, link t.me ou ID numérico (o comando 'grupos' mostra)
  - "@grupo_promocoes_1"
  - -1001234567890
  - grupo: -1009876543210      # supergrupo com tópicos (fórum): só os tópicos listados
    topicos: [149, 194132]
```

Em supergrupos com tópicos, listar só os tópicos que interessam faz o app ler **só** esses
tópicos (muito mais rápido que o grupo inteiro). O tópico "Geral" (ID 1) não pode ser lido
separado: se ele estiver na lista, o grupo é lido inteiro e só os tópicos escolhidos são usados.

### Produtos

```yaml
produtos:
  - nome: "Galaxy S25 (base)"
    incluir: ["s25"]                    # termos que identificam o produto
    excluir: ["plus", "s25+", "ultra", "s25u", "edge", "fe", "slim"]   # variantes que NÃO servem
    preco_max: 3500                     # alerta se à vista (PIX/boleto) ≤ isto...
    preco_max_parcelado: 3500           # ...ou se o total parcelado ≤ isto (opcional)
    preco_min: 1500                     # abaixo disso é acessório ou erro: ignora

exclusoes_globais: ["capa", "capinha", "pelicula", "película", "case", "carregador", "suporte", "cabo"]
```

- `incluir`/`excluir` ignoram maiúsculas, acentos e espaços ("S 25", "s-25" e "S25" são iguais;
  "S25+" vale como "s25 plus"). Uma variante é reconhecida quando aparece logo depois do termo
  ("S25 Ultra", "S25 5G FE").
- `exigir` (opcional) lista o que **também** precisa aparecer no anúncio: cada item é obrigatório
  e `ou` separa alternativas. Ex.: `exigir: ["7735hs ou 8840hs", "16gb"]` com `incluir: ["slim 3"]`
  só aceita Slim 3 com um desses processadores **e** 16 GB.
- `preco_min` é a faixa de sanidade: evita que o preço de uma capinha ou o valor de uma parcela
  seja lido como o preço do aparelho.
- Na dúvida, o app prefere **avisar a mais** do que deixar passar uma promoção.

### Validar no histórico antes de ligar

```bash
docker compose run --rm app importar        # baixa os últimos 90 dias (retomável; demora na 1ª vez)
docker compose run --rm app relatorio       # o que teria sido alertado nesses 90 dias
```

O relatório lista as ofertas que teriam gerado alerta, as acima do limite e o menor preço do
período. Compare com o que você lembra de ter visto e ajuste `excluir`/preços. O `importar` guarda
**todas** as mensagens com texto: para consultar um produto novo, basta colocá-lo na config e
rodar `relatorio` de novo, sem reimportar.

## Alertas em tempo real

1. Crie um bot no [@BotFather](https://t.me/BotFather) e coloque o token em `TG_BOT_TOKEN` no `.env`.
2. Abra o seu bot no Telegram e toque em **Iniciar** (um bot não pode mandar a primeira mensagem).
3. Rode `verificar`: ele mostra o seu ID numérico; coloque em `notificacao.chat_id` no `config.yaml`.
   O bot só manda mensagem para esse ID e não lê nada que mandem para ele.
4. `docker compose run --rm app testar-bot` manda um alerta de exemplo (marcado `[TESTE]`).
5. `docker compose up -d` liga o monitor (volta sozinho se a máquina reiniciar).
   Acompanhe com `docker compose logs -f` ou `data/logs/app.log`.

Ao ligar, o monitor busca o que chegou enquanto estava desligado e alerta o que tiver até 3 horas.
A cada hora, o log mostra um resumo (mensagens, alertas, repetidas, uso da IA).

Com o monitor ligado, `relatorio`, `classificar`, `testar-ia` e `backup` funcionam normalmente.
Os comandos que usam a sessão do Telegram (`importar`, `grupos`, `verificar`, `testar-bot`) pedem
para parar o monitor antes (`docker compose stop`) — o monitor já mantém o histórico atualizado.

### Gerenciar produtos pelo Telegram

Com o monitor ligado, mande comandos para o seu bot (só o seu ID é atendido; qualquer outra
pessoa é ignorada sem resposta):

| Comando | O que faz |
|---|---|
| `/produtos` | lista os produtos monitorados e os limites |
| `/novo` | cadastra (ou substitui) um produto — exemplo abaixo |
| `/preco <nome> <valor>` | muda o limite à vista e parcelado (`... <valor> parcelado <valor>` para separar) |
| `/remover <nome>` | para de monitorar |
| `/menor <nome>` | menor preço dos últimos 90 dias |
| `/ajuda` | mostra os comandos |

```
/novo Galaxy S25 Ultra
incluir: s25 ultra, s25u
excluir: edge, fe
max: 5500
parcelado: 5800
min: 3000
```

Vale na hora, sem reiniciar, e funciona igual a um produto do `config.yaml` (mesmas regras, IA,
deduplicação e histórico). Sem `min`, o padrão é metade do limite. O que é cadastrado pelo bot
fica no banco (`data/promo.db`) e vale por cima do `config.yaml` (mesmo nome = substitui;
`/remover` também esconde um produto do `config.yaml`). Grupos, IA e exclusões globais só mudam
no `config.yaml`.

## IA (opcional, gratuita)

As regras sempre rodam primeiro; a IA só confirma o que elas acharam (é a variante certa? não é
acessório?) e acerta o preço final (cupom, PIX, parcelamento). Usa modelos `:free` do OpenRouter,
sem créditos.

1. Crie uma chave em <https://openrouter.ai/settings/keys> (sugestão: limite de gasto US$ 0,01,
   assim nada pode ser cobrado) e coloque em `OPENROUTER_API_KEY` no `.env`.
2. No `config.yaml`: `ia.habilitada: true` e `ia.modelos` com IDs `:free` atuais (o 1º é o
   preferido; os outros, reserva). **Os modelos gratuitos mudam com frequência** — confira em
   <https://openrouter.ai/models?q=free>.
3. `docker compose run --rm app testar-ia --modelos <id1> <id2>` manda o mesmo lote de 20
   mensagens reais para cada modelo e mostra as respostas lado a lado.
4. `docker compose run --rm app classificar` passa o histórico pela IA (em lotes de 20; retomável
   no dia seguinte se a cota acabar). Depois, `relatorio` mostra o que a IA confirmou, corrigiu ou
   descartou.

**No tempo real:**

| Situação | O que acontece |
|---|---|
| Oferta clara (regras sem dúvida) | alerta na hora, sem IA |
| Duvidosa, IA confirma | alerta com o preço da IA (🤖 Confirmado pela IA) |
| Duvidosa, IA diz que não é o produto | não alerta (fica no log) |
| IA falha, demora > 12 s ou cota esgotada | alerta pelas regras, marcado "⚠ Não confirmado" |

**Privacidade:** só o texto público da promoção vai para a IA (sem nome de grupo nem dados da
conta). Modelos gratuitos podem usar o que recebem para treino. **Segurança:** as mensagens dos
grupos são tratadas como dados não confiáveis; a resposta da IA só é aceita como JSON validado
campo a campo (produto sim/não, preços, parcelas) e nunca vira comando nem muda a configuração.

## Limites do modo gratuito

| O quê | Limite | Como o app lida |
|---|---|---|
| OpenRouter (modelos `:free`, sem créditos) | 50 requisições/dia, 20/min | regras primeiro; IA só em dúvida; `ia.reserva_tempo_real` (padrão 20) guarda parte da cota para o tempo real; histórico em lotes de 20; contador local + consulta ao OpenRouter |
| Telegram (API de usuário) | pede pausas (FloodWait) se ler rápido demais | o importador lê devagar e espera o tempo pedido; a 1ª importação de 90 dias pode levar mais de 1 hora com muitos grupos |
| Oracle Free Tier (`VM.Standard.E2.1.Micro`) | 1/8 de CPU, 1 GB de RAM | container limitado a 384 MB, sem dependências pesadas; crie 2 GB de swap |
| Oracle Free Tier | pode **parar** VMs ociosas por 7 dias | se acontecer, religue pelo painel; o banco fica no disco e o monitor recupera as mensagens ao voltar |

## Rodando num servidor grátis (Oracle Cloud)

Resumo do que foi usado numa VM `VM.Standard.E2.1.Micro` (Ubuntu 24.04):

```bash
# swap de 2 GB (o build da imagem precisa)
sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab

# atualizações de segurança automáticas + Docker
sudo apt update && sudo apt -y upgrade
sudo apt -y install unattended-upgrades docker.io docker-compose-v2 git
sudo dpkg-reconfigure -plow unattended-upgrades
sudo usermod -aG docker $USER      # saia e entre de novo no ssh
```

Depois, siga a [Instalação](#instalação). Use um `TG_SESSION_NAME` diferente em cada máquina
(ex.: `promo-monitor-oracle`) e faça o `login` no servidor — **não copie** o arquivo de sessão de
outra máquina. Se já tiver o histórico importado em outro lugar, pode copiar só `data/promo.db`
(ou um backup) com `scp`.

- Nenhuma porta precisa ser aberta: a imagem Ubuntu da Oracle já libera só o SSH (com chave).
  **Não ative o `ufw`** (conflita com as regras da Oracle e pode trancar você fora).
- Se o seu repositório (um fork, por exemplo) for privado, use uma *deploy key* só de leitura
  (GitHub → Settings → Deploy keys) para o `git pull` no servidor.
- Para atualizar: `git pull && docker compose up -d --build`.

## Backup

O monitor copia o banco **uma vez por dia** (a partir das 4h, horário de Brasília) para
`data/backups/promo-AAAAMMDD.db` e mantém as **7 últimas** cópias. A cópia é consistente mesmo com
o monitor rodando e é verificada antes de substituir as antigas; se falhar, o bot avisa. Para
copiar na hora: `docker compose run --rm app backup`.

O backup **não** inclui a sessão do Telegram, de propósito: quem tiver o backup não controla a sua
conta. Para restaurar:

```bash
docker compose stop
cp data/backups/promo-AAAAMMDD.db data/promo.db && rm -f data/promo.db-wal data/promo.db-shm
docker compose up -d
```

Para guardar fora do servidor, copie a pasta `data/backups/` com `scp` (ela tem as mensagens dos
grupos: guarde em local privado).

## Comandos

Todos rodam com `docker compose run --rm app <comando>`:

| Comando | O que faz |
|---|---|
| `login` | login na conta do Telegram (interativo, uma vez por máquina) |
| `grupos [--yaml]` | lista seus grupos/canais (e tópicos) com ID |
| `verificar` | valida o `config.yaml`, os grupos e mostra o seu ID numérico |
| `importar [--dias N]` | importa o histórico (padrão 90 dias; retomável) |
| `relatorio [--dias N] [--todos]` | o que teria sido alertado no histórico (salvo em `data/relatorios/`) |
| `classificar [--max N]` | passa o histórico pela IA, respeitando a cota diária |
| `testar-ia [--modelos ...] [--lote N]` | compara modelos com o mesmo lote de mensagens |
| `testar-bot` | manda um alerta de exemplo pelo bot |
| `monitor` | monitor em tempo real (é o que `docker compose up -d` roda) |
| `backup` | copia o banco agora para `data/backups/` |
| `logout` | encerra a sessão no Telegram e apaga o arquivo de sessão |

## Segurança — leia

- O arquivo `data/sessions/*.session` dá **acesso total** à sua conta do Telegram. Ele fica só em
  `data/` (permissão 600), nunca vai para o git, para a imagem Docker nem para o backup.
- Segredos (`api_hash`, token do bot, chave do OpenRouter) ficam só no `.env` (permissão 600) e
  nunca aparecem em log ou mensagem de erro.
- `.env`, `config.yaml`, `data/` e `*.session` estão no `.gitignore`. Para quem for contribuir:
  `pip install pre-commit && pre-commit install` ativa o gitleaks e um bloqueio desses arquivos.
  O CI também roda o gitleaks em todo o histórico.
- Ative a **verificação em duas etapas** no Telegram. Para isolamento máximo, use uma conta
  secundária que só participe dos grupos de promoção.
- Use sessões diferentes em cada máquina (`TG_SESSION_NAME`); não copie a mesma sessão para duas
  máquinas rodando ao mesmo tempo.
- O container roda sem root, com sistema de arquivos somente leitura, sem capabilities, com
  limite de memória e **sem nenhuma porta publicada**.
- Mensagens dos grupos são dados não confiáveis: o app nunca abre os links e a IA não consegue
  executar nada (só devolve JSON validado).

**Suspeita de vazamento?**
1. Telegram → Configurações → Dispositivos → encerre a sessão **promo-monitor**.
2. Revogue o token do bot no @BotFather (`/revoke`).
3. Apague a chave no OpenRouter.
4. O `api_hash` não pode ser trocado: trate-o como segredo permanente.

## Desenvolvimento

```bash
docker compose build
docker run --rm --entrypoint python -v "$PWD/tests:/app/tests:ro" \
  -v "$PWD/config.example.yaml:/app/config.example.yaml:ro" -w /app \
  promo-monitor:local -m unittest discover -s tests -t . -v
```

Python 3.12, [Telethon](https://github.com/LonamiWebs/Telethon) (API de usuário do Telegram),
SQLite e a biblioteca padrão — de propósito, poucas dependências. `requirements.in` (diretas) →
`requirements.txt` (versões e hashes fixos, gerado com `pip-compile --generate-hashes`). O
Dependabot propõe atualizações toda semana e o CI testa cada uma.

## Licença

[MIT](LICENSE).

# Changelog

## Não publicado

- O painel e o editor voltam a ter largura máxima centralizada no desktop. A janela de teste de rotas também recupera o limite anterior.
- O serviço do Compose passa de `fire2api` para `app`. A imagem e o volume mantêm os nomes anteriores.
- O Compose lê `HOST` e `PORT` com `docker compose --env-file stack.env up -d`. O padrão é `127.0.0.1`. Para acesso direto na rede interna, use o IP da LAN ou `0.0.0.0` para todas as interfaces IPv4. Revise a exposição de instalações existentes. O Python nativo continua lendo `.env`.
- O motor Firebird usa GET somente leitura, espera de até cinco segundos por bloqueio e cancelamento nativo. Fecha cursores mesmo ao atingir o limite de linhas, invalida conexões após falha de commit ou rollback e protege a próxima execução contra cancelamentos atrasados. O Firebird 4 e 5 também recebem o timeout de instrução com cliente compatível.
- Escritas com `RETURNING` diferenciam linhas com valores nulos de atualizações ou exclusões sem correspondência no Firebird 3 e 4. Os novos testes opcionais usam bases temporárias e verificam as tabelas de monitoramento.
- O parser de SQL preserva literais, identificadores e comentários durante a detecção e o envio de parâmetros. Revise consultas com nomes reservados ou `WITH LOCK` em GET. Entradas duplicadas, nulos obrigatórios, números inválidos e opções GET em escritas são rejeitados. A validação de regex tem limite de 25 ms por regra. Reinstale as dependências para incluir `regex`.
- A recarga lê rotas e parâmetros em duas consultas consistentes. O painel usa uma listagem resumida. A troca de rotas evita empilhar callbacks de inicialização e preserva os endpoints fixos.
- Sessões administrativas passam a validar o identificador do navegador e exigem novo login. A autenticação rejeita cabeçalhos ambíguos, aplica limites a corpos fragmentados e registra o identificador da requisição na auditoria do painel.
- A nova página inicial em português e inglês inclui um exemplo interativo de SQL, HTTP e JSON. O GitHub Pages publica apenas `lp/out`, gerado por `python lp/build.py` após validar links e âncoras.

## 1.0.0 - 2026-12-19

- O painel NiceGUI 4 usa Tailwind local e navegação responsiva. O editor SQL em tela cheia, os parâmetros editáveis em linha e os testes de rotas aproveitam toda a largura disponível no desktop.
- A seção de execução e limites agora aceita apenas concorrência global e por chave, teto de linhas, tamanho do lote e tentativas de autenticação. O teto padrão passou para 10.000 linhas.
- A espera por vaga tem um único prazo de 300 ms. Uma chave saturada deixa as vagas globais livres para outras chaves. A execução expira em 60 s e a desconexão do cliente solicita cancelamento.
- Histórico de 500 execuções finalizadas, corpo de até 1 MiB, idempotência de 24 h, sessão de 30 min e bloqueio de 5 min por falhas em 60 s passam a ser fixos.
- A API deixa de configurar CORS. Quem precisa de acesso entre origens deve configurar as origens permitidas no proxy HTTPS.
- `GET /health` substitui `/ready` e verifica SQLite, revisão Alembic e Firebird. Retorna 503 se alguma verificação falhar. Atualize as sondas antes da migração.
- O Compose publica a porta 8000 somente em `127.0.0.1`. Use um proxy HTTPS para acesso externo.
- Listagens de rotas omitem o SQL. A edição continua disponível no detalhe autenticado. Erros de validação omitem os valores recebidos.
- Cabeçalhos de segurança também nas rejeições de tamanho, autenticação obrigatória para rotas dinâmicas e reserva da chave de idempotência quando o resultado de uma escrita é incerto.
- Dependências de execução e desenvolvimento atualizadas. A imagem Ubuntu recebe as correções disponíveis na construção. O `pip` e as ferramentas de desenvolvimento ficam fora da imagem final.
- O metastore existente mantém a revisão inicial, os IDs e os relacionamentos.

## 0.0.3

- Versão exibida pelo runtime, OpenAPI, health check e painel carregada diretamente de `[project].version` no `pyproject.toml`.

## 0.0.1 - 2026-07-15

- Script independente para incrementar `project.version`, criar o commit de versão e adicionar a tag Git correspondente com validação de árvore limpa.
- Painel administrativo com lista de rotas compacta e responsiva, campos simplificados e exclusão movida para uma zona de perigo no editor.
- Fluxo principal do Docker Compose simplificado: `docker compose up -d` agora recompila a imagem local antes de iniciar ou recriar o serviço.
- README reestruturado com apresentação profissional, instalação Docker-first, atualização, operação e avisos de segurança.
- Primeira beta pública do Fire2API by Markware sob Apache-2.0.
- Backend FastAPI, painel NiceGUI responsivo e rotas dinâmicas GET/POST/PUT/PATCH/DELETE.
- Editor SQL CodeMirror com parâmetros canônicos em maiúsculas e entrada case-insensitive.
- Autenticação administrativa, Access Keys por SHA-256, expiração de sessão revalidada por ação e proteção básica contra força bruta.
- Transações explícitas, cancelamento, timeout terminal, histórico, auditoria e idempotência sem armazenamento de payload ou resposta.
- Metastore SQLite inicial limpo em migration única; versões pré-beta não possuem caminho de upgrade.
- Imagem Docker sem estado incorporado, base fixada por digest, dependências apenas de runtime, SBOM e gates de secrets/CVEs.
- Instruções de produção com HTTPS obrigatório no reverse proxy para qualquer acesso externo.

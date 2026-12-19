#!/usr/bin/env bash
# Diz se o push traz migration que quebra o código anterior: com deploy automático,
# a versão velha roda alguns segundos contra o schema novo, e o rollback por tag
# volta para ela. Nesses casos o deploy automático para e espera o workflow manual.
#
# Uso: migracoes-destrutivas.sh <sha-base> <sha-depois>
#   sha-base: o do último deploy bem-sucedido em produção (o workflow pega na API de deployments). Comparar com o
#   push anterior deixaria passar a migration de um push barrado ou de um deploy que falhou.
#   MANAGE: comando que roda o manage.py (ex.: "docker run --rm ... python manage.py")
# Escreve destrutiva=true|false em $GITHUB_OUTPUT.
#
# Olha o SQL do sqlmigrate, comando a comando:
#   DROP TABLE/COLUMN, RENAME, SET NOT NULL;
#   DROP DEFAULT: AddField NOT NULL com default, que o Django tira depois de preencher. O INSERT do código anterior
#     (os segundos do deploy e o rollback por tag) não manda a coluna e quebra. Use db_default= no AddField;
#   ADD COLUMN ... NOT NULL sem DEFAULT, salvo em tabela criada na mesma migration.
# ponytail: RunPython que apaga dado passa sem aviso.
set -euo pipefail

antes=$1
depois=$2
saida="${GITHUB_OUTPUT:-/dev/stdout}"

if ! git cat-file -e "${antes}^{commit}" 2>/dev/null; then
    echo "::warning::Commit anterior ausente (push forçado ou primeiro push): tratado como destrutivo."
    echo "destrutiva=true" >> "$saida"
    exit 0
fi

destrutiva=false
while IFS= read -r arquivo; do
    [ -n "$arquivo" ] || continue
    app=$(cut -d/ -f3 <<<"$arquivo")
    nome=$(basename "$arquivo" .py)
    sql=$($MANAGE sqlmigrate "$app" "$nome" </dev/null)
    comandos=$(tr '\n' ' ' <<<"$sql" | tr ';' '\n')
    criadas=$(grep -oEi 'CREATE TABLE "[^"]+"' <<<"$comandos" | cut -d'"' -f2 || true)
    achados=$(
        grep -Ei 'DROP TABLE|DROP COLUMN|RENAME|SET NOT NULL|DROP DEFAULT' <<<"$comandos" || true
        grep -Ei 'ADD COLUMN [^;]*NOT NULL' <<<"$comandos" | grep -Eiv 'DEFAULT' | while IFS= read -r c; do
            tabela=$(grep -oEi 'ALTER TABLE "[^"]+"' <<<"$c" | cut -d'"' -f2)
            grep -qxF "$tabela" <<<"$criadas" || echo "$c"
        done || true
    )
    if [ -n "$achados" ]; then
        echo "::warning file=$arquivo::Migration destrutiva (com DROP DEFAULT: use db_default= no AddField)"
        sed -E 's/^ +//' <<<"$achados"
        destrutiva=true
    fi
done < <(git diff --name-only --diff-filter=A "$antes" "$depois" -- 'backend/apps/*/migrations/0*.py')

echo "destrutiva=$destrutiva" >> "$saida"

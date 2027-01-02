#!/usr/bin/env bash
#
# Licensed to the Apache Software Foundation (ASF) under one or more
# contributor license agreements.  See the NOTICE file distributed with
# this work for additional information regarding copyright ownership.
# The ASF licenses this file to You under the Apache License, Version 2.0
# (the "License"); you may not use this file except in compliance with
# the License.  You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#

# Fork-only tooling for measuring apache/grails-core#17309 (test selection) in shadow mode; not part of that
# pull request.
#
# Applies one change to the working tree, uncommitted, so that selectTests -Pgrails.test.base=HEAD sees it as
# the change of a build whose index was made from HEAD:
#   revert-<commit>  undoes the main-source part of a commit (every path under src/main), leaving its tests in
#                    place, as if the fix had never been made while its tests had;
#   <name>           one of the mutations below.
# Writes the test sources the commit added or changed to the file named by the second argument (empty for a
# mutation), for the report to check that the test classes they declare are selected.

set -euo pipefail

change="$1"
expected_tests="${2:-/dev/null}"
: > "$expected_tests"

mutate() {
    local file="$1" from="$2" to="$3"
    if ! grep -qF -- "$from" "$file"; then
        echo "::error::${change}: '${from}' is not in ${file}" >&2
        exit 1
    fi
    FROM="$from" TO="$to" perl -0pi -e 's/\Q$ENV{FROM}\E/$ENV{TO}/' "$file"
}

case "$change" in
    revert-*)
        commit="${change#revert-}"
        git rev-parse --verify --quiet "${commit}^{commit}" > /dev/null || {
            echo "::error::${change}: ${commit} is not in this checkout" >&2
            exit 1
        }
        git diff "${commit}^" "${commit}" -- ':(glob)**/src/main/**' | git apply -R
        git diff --name-only --diff-filter=AM "${commit}^" "${commit}" -- \
                ':(glob)**/src/test/**/*.groovy' ':(glob)**/src/test/**/*.java' \
                ':(glob)**/src/integration-test/**/*.groovy' ':(glob)**/src/integration-test/**/*.java' \
            | sort -u | while read -r source; do [[ -f "$source" ]] && echo "$source"; done > "$expected_tests" || true
        ;;
    misnamed-source-file)
        # WriterFilteringMap.groovy declares WriteFilteringMap: a file whose name is not its class's
        mutate grails-core/src/main/groovy/grails/config/external/WriterFilteringMap.groovy \
            '"$keyPrefix$key." as String' '"$keyPrefix$key:" as String'
        ;;
    *)
        echo "::error::unknown change ${change}" >&2
        exit 1
        ;;
esac

if git diff --quiet; then
    echo "::error::${change} changed nothing" >&2
    exit 1
fi
git diff --stat
if [[ -s "$expected_tests" ]]; then
    echo "Test sources the commit added or changed:"
    sed 's/^/  /' "$expected_tests"
fi

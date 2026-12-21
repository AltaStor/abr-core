# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Norvitex OU (AltaStor.com)

[pscustomobject]@{
    paths = @($AbrArgs.paths | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) })
}

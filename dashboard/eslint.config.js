import js from '@eslint/js'
import tseslint from 'typescript-eslint'

export default tseslint.config(
    { ignores: ['dist/**'] },
    {
        files: ['browser/**/*.mjs'],
        languageOptions: {
            globals: {
                process: 'readonly',
                console: 'readonly',
                window: 'readonly',
                document: 'readonly',
                performance: 'readonly',
                innerWidth: 'readonly',
            },
        },
    },
    js.configs.recommended,
    ...tseslint.configs.recommended,
)

# Contributing Guidelines

Thank you for considering contributing to this project! Please follow the guidelines below to ensure a smooth contribution process.

## Getting Started
1. **Fork the Repository**: Click the "Fork" button on the repository’s page.
2. **Clone Your Fork**: Run the following command:
   ```sh
   git clone https://github.com/<your-account>/PixelPings.git
   ```
3. **Install the dependencies** as described in the [README](readme.md#requirements).
4. **Create a Branch**: Use a descriptive branch name for your changes:
   ```sh
   git checkout -b feature/your-feature-name
   ```

## Making Changes
- Follow the project's coding style: Python 3 with type hints, standard library only where possible, and Doxygen-compatible comments (`## @file`, `## @brief`, `@param`, `@return`) as in the existing scripts.
- Keep commits focused and meaningful.
- Write clear commit messages following conventional commit format.
- Run the tests before you commit:
  ```sh
  python3 -m unittest
  ```
- Add tests for new behaviour where you can, and update documentation if applicable: [readme.md](readme.md) for usage and results, and [pixelMorse.md](pixelMorse.md) for changes to the Morse signalling.
- Test against the live canvas sparingly. Prefer `--dry-run` and offline simulations, stay within the Pixelpings rate limits, and use a quiet pixel or area so you do not paint over other people's work.

## Submitting a Pull Request
1. **Push to Your Fork**:
   ```sh
   git push origin feature/your-feature-name
   ```
2. **Open a Pull Request**:
   - Navigate to the original repository.
   - Click on "New Pull Request".
   - Select your branch and provide a clear description of your changes.

## Code Review Process
- PRs will be reviewed by maintainers.
- Be open to feedback and make necessary changes.
- Keep your branch up to date by **rebasing** it onto `main` (`git rebase main`) rather than merging `main` into it.

## Reporting Issues
- Check if the issue has already been reported.
- Provide detailed information, including steps to reproduce the issue.
- Use clear and concise language.

## Licensing
By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE) that covers this project.

## Community Standards
- Follow the [Code of Conduct](code_of_conduct.md).
- Be respectful and collaborative.

Happy Coding! 🚀

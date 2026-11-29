import os
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()


class GeminiService:
    """Dịch vụ giao tiếp với Google Gemini API (hội thoại đa phương thức và cô đọng ký ức)."""

    def __init__(
        self,
        api_key: str | None = None,
        system_prompt: str = "",
        model_name: str = "gemini-flash-lite-latest",
    ):
        self.model_name = model_name
        self.system_prompt = system_prompt
        self.client = genai.Client(api_key=api_key)

    @staticmethod
    def to_contents(history: list[dict]) -> list[types.Content]:
        contents: list[types.Content] = []
        for item in history:
            text = (item.get("content") or "").strip()
            if not text:
                continue
            role = "user" if item.get("role") == "user" else "model"
            if contents and contents[-1].role == role:
                prev_text = contents[-1].parts[0].text or ""
                contents[-1] = types.Content(
                    role=role,
                    parts=[types.Part(text=f"{prev_text}\n{text}")],
                )
            else:
                contents.append(types.Content(role=role, parts=[types.Part(text=text)]))
        return contents

    def ask(
        self,
        prompt: str,
        history: list[dict] | None = None,
        extra_instruction: str | None = None,
        images: list[tuple[bytes, str]] | None = None,
    ) -> str:
        if history:
            contents = self.to_contents(history)
        else:
            contents = [types.Content(role="user", parts=[types.Part(text=prompt or "...")])]

        if images and contents:
            image_parts = [
                types.Part.from_bytes(data=img_bytes, mime_type=mime_type)
                for img_bytes, mime_type in images
            ]
            last = contents[-1]
            contents[-1] = types.Content(
                role=last.role,
                parts=list(last.parts) + image_parts,
            )

        sys_instruction = self.system_prompt
        if extra_instruction:
            sys_instruction = f"{sys_instruction}\n\n{extra_instruction}".strip()

        output = self.client.models.generate_content(
            model=self.model_name,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=sys_instruction,
                max_output_tokens=1500,
            ),
        )
        try:
            return (output.text or "").strip()
        except ValueError:
            return ""

    def condense_memories(self, existing_notes: str) -> str:
        """Tự động khử trùng lặp, giải quyết mâu thuẫn và cô đọng hồ sơ cá nhân."""
        if not existing_notes or not existing_notes.strip():
            return ""

        instruction = (
            "Bạn là trợ lý quản lý ký ức thông minh. Dưới đây là danh sách các đặc điểm, ghi chú về một thành viên Discord:\n"
            f"{existing_notes}\n\n"
            "Yêu cầu:\n"
            "1. Lọc bỏ các thông tin trùng lặp, tương tự nhau.\n"
            "2. Nếu có thông tin mâu thuẫn (ví dụ vừa thích vừa ghét cùng một thứ), ưu tiên thông tin ở cuối danh sách.\n"
            "3. Tóm tắt cô đọng thành tối đa 4 đến 5 đặc điểm súc tích nhất, ngăn cách nhau bằng dấu gạch đứng ' | '.\n"
            "4. CHỈ TRẢ VỀ chuỗi tóm tắt phân tách bằng ' | ', không thêm bất kỳ lời dẫn giải, mở bài hay định dạng nào khác."
        )
        try:
            output = self.client.models.generate_content(
                model=self.model_name,
                contents=instruction,
            )
            condensed = (output.text or "").strip()
            if condensed and len(condensed) >= 5:
                return condensed
        except Exception as e:
            print(f"[LuLu Condense Error] Lỗi khi tóm tắt ký ức: {e}")
        return existing_notes


gemini_service = GeminiService(
    api_key=os.getenv("LLM"),
    system_prompt=os.getenv("SYSTEM_PROMPT") or "",
)
client = gemini_service.client


def _to_contents(history: list[dict]) -> list[types.Content]:
    return gemini_service.to_contents(history)


def ask_llm(
    prompt: str,
    history: list[dict] | None = None,
    extra_instruction: str | None = None,
    images: list[tuple[bytes, str]] | None = None,
) -> str:
    return gemini_service.ask(prompt, history=history, extra_instruction=extra_instruction, images=images)


def condense_memories(existing_notes: str) -> str:
    return gemini_service.condense_memories(existing_notes)

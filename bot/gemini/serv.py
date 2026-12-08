import os
import re
from urllib.parse import urlparse
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()


def _parse_bool_flag(raw: str | None, default: bool = True) -> bool:
    cleaned = (raw or "").strip().strip('"').strip("'").lower()
    if not cleaned:
        return default
    if cleaned in {"0", "false", "no", "off"}:
        return False
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    return default


class GeminiService:
    """Dịch vụ giao tiếp với Google Gemini API (hội thoại đa phương thức và cô đọng ký ức)."""

    def __init__(
        self,
        api_key: str | None = None,
        system_prompt: str = "",
        model_name: str = "gemini-flash-lite-latest",
        embedding_model: str = "gemini-embedding-001",
        embedding_dim: int = 768,
        enable_search_grounding: bool = True,
        search_model: str = "gemini-flash-lite-latest",
    ):
        self.model_name = model_name
        self.system_prompt = system_prompt
        self.embedding_model = embedding_model
        self.embedding_dim = embedding_dim
        self.enable_search_grounding = enable_search_grounding
        self.search_model = search_model
        self.client = genai.Client(api_key=api_key)

    @staticmethod
    def extract_search_queries(output) -> list[str]:
        """Trích xuất danh sách truy vấn tìm kiếm thực tế từ grounding_metadata của Gemini."""
        candidates = getattr(output, "candidates", None)
        if not isinstance(candidates, list) or not candidates:
            return []
        metadata = getattr(candidates[0], "grounding_metadata", None)
        if metadata is None:
            return []
        queries = getattr(metadata, "web_search_queries", None)
        if not isinstance(queries, list) or not queries:
            return []
        return [q.strip() for q in queries if isinstance(q, str) and q.strip()]

    @staticmethod
    def extract_grounding_sources(output, max_sources: int = 3) -> list[tuple[str, str]]:
        """Trích xuất danh sách (tiêu đề, URL) hợp lệ từ grounding_metadata của Gemini."""
        candidates = getattr(output, "candidates", None)
        if not isinstance(candidates, list) or not candidates:
            return []
        metadata = getattr(candidates[0], "grounding_metadata", None)
        if metadata is None:
            return []
        chunks = getattr(metadata, "grounding_chunks", None)
        if not isinstance(chunks, list) or not chunks:
            return []

        sources: list[tuple[str, str]] = []
        seen_uris: set[str] = set()
        for chunk in chunks:
            web = getattr(chunk, "web", None)
            if web is None:
                continue
            raw_uri = getattr(web, "uri", None)
            if not isinstance(raw_uri, str):
                continue
            uri = raw_uri.strip()
            if not uri.startswith(("http://", "https://")) or uri in seen_uris:
                continue
            seen_uris.add(uri)

            title_val = getattr(web, "title", None)
            domain_val = getattr(web, "domain", None)
            if isinstance(title_val, str) and title_val.strip():
                raw_title = title_val
            elif isinstance(domain_val, str) and domain_val.strip():
                raw_title = domain_val
            else:
                raw_title = urlparse(uri).netloc

            clean_title = " ".join(re.sub(r"[\[\]()<>|\r\n]+", " ", raw_title).split())
            if not clean_title:
                clean_title = "Nguồn"
            elif len(clean_title) > 45:
                clean_title = clean_title[:42].rstrip() + "..."

            sources.append((clean_title, uri))
            if len(sources) >= max_sources:
                break
        return sources

    @staticmethod
    def format_sources_footer(sources: list[tuple[str, str]], max_length: int = 1900) -> str:
        """Định dạng phần chân trang trích dẫn nguồn gọn gàng, ẩn embed preview cho Discord."""
        if not sources:
            return ""
        prefix = "-# Nguồn: "
        items: list[str] = []
        current_len = len(prefix)
        for title, uri in sources:
            part = f"[{title}](<{uri}>)"
            sep_len = 3 if items else 0
            if current_len + sep_len + len(part) > max_length:
                break
            items.append(part)
            current_len += sep_len + len(part)
        if not items:
            return ""
        return prefix + " • ".join(items)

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

    def search(
        self,
        query: str,
        current_time_text: str | None = None,
        model_name: str | None = None,
    ) -> tuple[str, list[tuple[str, str]], list[str]]:
        """Tra cứu thông tin thời gian thực bằng Google Search Grounding trên model chuyên trách."""
        clean_query = (query or "").strip()
        if not clean_query:
            return "", [], []

        sys_parts: list[str] = []
        if self.system_prompt:
            sys_parts.append(self.system_prompt)
        if current_time_text:
            sys_parts.append(f"THỜI GIAN HIỆN TẠI: {current_time_text}")
        sys_parts.append(
            "NHIỆM VỤ TRA CỨU GOOGLE SEARCH:\n"
            "- BẮT BUỘC sử dụng công cụ Google Search để kiểm chứng và lấy thông tin thực tế mới nhất cho yêu cầu của người dùng.\n"
            "- Tổng hợp câu trả lời ngắn gọn, chính xác bằng tiếng Việt tự nhiên theo giọng Lucia.\n"
            "- Không tự bịa ngày tháng, số liệu hoặc đường dẫn URL."
        )
        config = types.GenerateContentConfig(
            system_instruction="\n\n".join(sys_parts),
            max_output_tokens=1500,
            tools=[types.Tool(google_search=types.GoogleSearch())],
        )

        used_model = (model_name or self.search_model).strip() or self.model_name
        try:
            output = self.client.models.generate_content(
                model=used_model,
                contents=clean_query,
                config=config,
            )
        except Exception as e:
            err_lower = str(e).lower()
            if used_model != self.model_name and ("404" in err_lower or "not found" in err_lower):
                print(f"[LuLu Search Fallback] Model {used_model} không khả dụng ({e}), chuyển sang {self.model_name} (giữ Google Search)")
                used_model = self.model_name
                output = self.client.models.generate_content(
                    model=used_model,
                    contents=clean_query,
                    config=config,
                )
            else:
                raise

        try:
            text = (output.text or "").strip()
        except ValueError:
            text = ""

        sources = self.extract_grounding_sources(output)
        queries = self.extract_search_queries(output)
        print(f"[LuLu Search] Model={used_model} | Queries={queries} | Nguồn={len(sources)}")
        return text, sources, queries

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

    def summarize_conversation(self, existing_summary: str, messages_chunk: list[dict]) -> str:
        """Gộp bản tóm tắt cũ và đoạn hội thoại sắp cắt thành bản tóm tắt ngắn gọn."""
        if not messages_chunk:
            return existing_summary
        lines = []
        for item in messages_chunk:
            content = (item.get("content") or "").strip()
            if content:
                role_lbl = "LuLu" if item.get("role") == "model" else "Người dùng"
                lines.append(f"- {role_lbl}: {content[:240]}")
        if not lines:
            return existing_summary
        transcript = "\n".join(lines[-24:])
        prev_block = f"Tóm tắt trước đó:\n{existing_summary}\n\n" if existing_summary.strip() else ""
        instruction = (
            "Bạn là trợ lý tóm tắt mạch hội thoại cho bot Discord LuLu.\n"
            f"{prev_block}"
            "Đoạn hội thoại cũ sắp bị cắt khỏi lịch sử ngắn hạn:\n"
            f"{transcript}\n\n"
            "Hãy viết lại MỘT đoạn tóm tắt tiếng Việt ngắn gọn (tối đa 400 ký tự), giữ lại các chủ đề, sự kiện và quyết định quan trọng. "
            "Không bịa thêm thông tin, chỉ trả về nội dung tóm tắt."
        )
        try:
            output = self.client.models.generate_content(
                model=self.model_name,
                contents=instruction,
            )
            summary = (output.text or "").strip()
            if summary:
                return summary[:500]
        except Exception as e:
            print(f"[LuLu Summary Error] Lỗi khi tóm tắt phiên: {e}")
        return existing_summary

    def embed_text(self, text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list[float] | None:
        """Tạo vector embedding 768 chiều cho truy hồi ký ức ngữ nghĩa."""
        clean = (text or "").strip()
        if not clean:
            return None
        try:
            result = self.client.models.embed_content(
                model=self.embedding_model,
                contents=clean[:2000],
                config=types.EmbedContentConfig(
                    task_type=task_type,
                    output_dimensionality=self.embedding_dim,
                ),
            )
            embeddings = getattr(result, "embeddings", None) or []
            if embeddings and getattr(embeddings[0], "values", None):
                return [float(x) for x in embeddings[0].values]
        except Exception as e:
            print(f"[LuLu Embed Error] Không thể tạo embedding: {e}")
        return None


gemini_service = GeminiService(
    api_key=os.getenv("LLM"),
    system_prompt=os.getenv("SYSTEM_PROMPT") or "",
    enable_search_grounding=_parse_bool_flag(os.getenv("ENABLE_SEARCH_GROUNDING"), default=True),
    search_model=(os.getenv("SEARCH_MODEL") or "").strip() or "gemini-flash-lite-latest",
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
    return gemini_service.ask(
        prompt,
        history=history,
        extra_instruction=extra_instruction,
        images=images,
    )


def search_llm(
    query: str,
    current_time_text: str | None = None,
    model_name: str | None = None,
) -> tuple[str, list[tuple[str, str]], list[str]]:
    return gemini_service.search(
        query,
        current_time_text=current_time_text,
        model_name=model_name,
    )


def condense_memories(existing_notes: str) -> str:
    return gemini_service.condense_memories(existing_notes)


def summarize_conversation(existing_summary: str, messages_chunk: list[dict]) -> str:
    return gemini_service.summarize_conversation(existing_summary, messages_chunk)


def embed_text(text: str, task_type: str = "RETRIEVAL_DOCUMENT") -> list[float] | None:
    return gemini_service.embed_text(text, task_type=task_type)
